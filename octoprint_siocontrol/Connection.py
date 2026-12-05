# import fnmatch
import glob
import os
import re

# import sys
import threading
import time

import serial
import serial.tools.list_ports

import octoprint.plugin

# from octoprint.filemanager import valid_file_type
# from octoprint.filemanager.destinations import FileDestinations
from octoprint.settings import settings

try:
    import winreg
except ImportError:
    try:
        import _winreg as winreg  # type: ignore
    except ImportError:
        pass

regex_serial_devices = re.compile(r"^(?:ttyUSB|ttyACM|tty\.usb|cu\.|cuaU|ttyS|rfcomm).*")
"""Regex used to filter out valid tty devices"""

IO_TYPE_IDS = {
    "active_in_high": 0,
    "active_in_low": 2,
    "active_out_high": 1,
    "active_out_low": 1,
    "active_lp_in_high": 3,
    "active_lp_in_low": 4,
}
LONG_PRESS_INPUT_FALLBACKS = {
    "active_lp_in_high": "active_in_high",
    "active_lp_in_low": "active_in_low",
}
IO_TYPE_CAPABILITY_TIMEOUT_SECONDS = 5
IO_TYPE_SAVE_TIMEOUT_SECONDS = 15


class Connection:
    def __init__(self, plugin):
        self._logger = plugin._logger
        self._printer = plugin._printer
        self._printer_profile_manager = plugin._printer_profile_manager
        self._plugin_manager = plugin._plugin_manager
        self._identifier = plugin._identifier
        self._settings = plugin._settings
        self.plugin = plugin
        self.readThread = None
        self.pauseReadThread = False
        self.readThreadStop = False
        self.writeThread = None
        self.pauseWriteThread = False
        self.writeThreadStop = False
        self._connected = False
        self.serialConn = None
        self.gCodeExtrusion = 0
        self.boxExtrusion = 0
        self.boxExtrusionOffset = 0
        self.IOCount = 0
        self.commandQueue = []
        self.ioTypeSyncState = None
        self.currentIOTypeConfiguration = None
        self.supportsLongPressInputs = None
        self.ioTypeCapabilityStartedAt = None
        self.ioTypeSaveState = None
        self.ioTypeSaveExpected = None
        self.ioTypeSaveConfigurations = None
        self.ioTypeSaveMessage = ""
        self.ioTypeSaveResult = ""
        self.ioTypeSaveStartedAt = None
        self.ioTypeSaveQueuedCommands = []
        self.enableCommandQueue = False
        self.deviceIsCompatible = False

        # this value should eventually be exposed.
        # It could be different depending on the controler
        self.iReadTimeoutCounterMax = 15

    def getVersionCompatibilty(self):
        self.send("VC")

    def query_io_type_capabilities(self):
        if not self.is_connected():
            return

        self.ioTypeSyncState = "capabilities"
        self.supportsLongPressInputs = None
        self.ioTypeCapabilityStartedAt = None
        self.send("TC")

    def _parse_io_type_constants(self, io_type_report):
        if not io_type_report.startswith("TC "):
            return None

        type_constants = {}
        try:
            for token in io_type_report[3:].split(","):
                if not token:
                    continue
                type_name, type_id = token.split(":", 1)
                type_constants[type_name] = int(type_id)
        except (ValueError, TypeError):
            self._logger.error("Invalid IO type constants from SIO: %s", io_type_report)
            return None
        return type_constants

    def _handle_io_type_capabilities(self, type_constants):
        self.supportsLongPressInputs = (
            type_constants is not None
            and type_constants.get("LP_INPUT") == IO_TYPE_IDS["active_lp_in_high"]
            and type_constants.get("LP_INPUT_PULLUP")
            == IO_TYPE_IDS["active_lp_in_low"]
        )
        self.ioTypeCapabilityStartedAt = None

        if self.supportsLongPressInputs:
            self._logger.info("SIO firmware supports long-press input types.")
        else:
            self._logger.warning(
                "SIO firmware does not report long-press input types; configured long-press inputs will use normal input modes."
            )
        self.plugin.set_long_press_compatibility_warning(
            self.supportsLongPressInputs
        )
        self.ioTypeSyncState = "reading"
        self.send("IOT")

    def _fallback_from_missing_io_type_capabilities(self):
        if self.ioTypeSyncState != "capabilities":
            return

        if self.commandQueue and self.commandQueue[0] == b"TC\n":
            self.commandQueue.pop(0)
        self._logger.warning(
            "Timed out waiting for SIO type capabilities; treating long-press input types as unsupported."
        )
        self._handle_io_type_capabilities(None)

    def _parse_io_type_report(self, io_type_report):
        type_tokens = io_type_report[3:].split(",")
        if type_tokens and type_tokens[-1] == "":
            type_tokens.pop()
        try:
            return [int(type_token) for type_token in type_tokens]
        except ValueError:
            self._logger.error("Invalid IO type report from SIO: %s", io_type_report)
            return None

    def _build_configured_io_types(self, configurations, current_types):
        configured_modes = {}
        for configuration in configurations:
            if not isinstance(configuration, dict):
                self._logger.error(
                    "Invalid IO configuration in SIO settings: %s", configuration
                )
                return None

            mode = configuration.get("active_mode")
            if not isinstance(mode, str) or mode not in IO_TYPE_IDS:
                continue
            try:
                io_index = int(configuration["pin"])
            except (KeyError, TypeError, ValueError):
                self._logger.error(
                    "Invalid IO pin in SIO configuration: %s", configuration
                )
                return None

            if io_index < 0:
                continue
            if io_index >= len(current_types):
                self._logger.error(
                    "Configured SIO IO%d is out of range; firmware reports %d IO points.",
                    io_index,
                    len(current_types),
                )
                return None

            previous_mode = configured_modes.get(io_index)
            if previous_mode is not None and previous_mode != mode:
                self._logger.error(
                    "Conflicting active modes configured for SIO IO%d; skipping IO type update.",
                    io_index,
                )
                return None
            configured_modes[io_index] = mode

        updated_types = current_types[:]
        for io_index, mode in configured_modes.items():
            effective_mode = mode
            if (
                not self.supportsLongPressInputs
                and mode in LONG_PRESS_INPUT_FALLBACKS
            ):
                effective_mode = LONG_PRESS_INPUT_FALLBACKS[mode]
            updated_types[io_index] = IO_TYPE_IDS[effective_mode]

        return updated_types

    def save_io_types(self, configurations):
        if not self.is_connected():
            return False, "Connect to the SIO controller before saving its I/O map."
        if not isinstance(configurations, list):
            return False, "The I/O configuration must be a list."
        if self.ioTypeSaveState is not None:
            return False, "An I/O map save is already in progress."
        if self.currentIOTypeConfiguration is None:
            return False, "The firmware's current I/O map has not been received yet."
        if self.commandQueue:
            return False, "Wait for pending SIO commands to finish before saving."

        updated_types = self._build_configured_io_types(
            configurations, self.currentIOTypeConfiguration
        )
        if updated_types is None:
            return False, "The I/O configuration is invalid; the firmware was not changed."

        self.ioTypeSaveExpected = updated_types
        self.ioTypeSaveConfigurations = configurations
        self.ioTypeSaveStartedAt = time.monotonic()
        self.ioTypeSaveQueuedCommands = []
        self.ioTypeSaveMessage = "Applying and saving the I/O map to firmware EEPROM..."
        self.ioTypeSaveResult = "in_progress"

        if updated_types == self.currentIOTypeConfiguration:
            self.ioTypeSaveState = "saving"
            self._queue_io_type_save_command("SIO")
        else:
            self.ioTypeSaveState = "applying"
            config_string = ",".join(
                "{:02d}".format(type_id) for type_id in updated_types
            )
            self._queue_io_type_save_command("CIO {}".format(config_string))

        return True, self.ioTypeSaveMessage

    def _queue_io_type_save_command(self, command):
        queued_command = "{}\n".format(command).encode()
        self.ioTypeSaveQueuedCommands.append(queued_command)
        self.send(command)

    def _finish_io_type_save(self, success, message):
        configurations = self.ioTypeSaveConfigurations
        self.ioTypeSaveState = None
        self.ioTypeSaveExpected = None
        self.ioTypeSaveConfigurations = None
        self.ioTypeSaveStartedAt = None
        self.ioTypeSaveQueuedCommands = []

        if success:
            previous_configurations = self._settings.get(["sio_configurations"])
            try:
                self._settings.set(["sio_configurations"], configurations)
                self._settings.save()
            except Exception:
                self._settings.set(
                    ["sio_configurations"], previous_configurations
                )
                self._logger.exception(
                    "Firmware saved the I/O map, but OctoPrint could not save its I/O configuration."
                )
                self.ioTypeSaveMessage = (
                    "Firmware EEPROM was updated, but OctoPrint could not save its "
                    "I/O configuration. Check the OctoPrint log."
                )
                self.ioTypeSaveResult = "failure"
                return

        self.ioTypeSaveMessage = message
        self.ioTypeSaveResult = "success" if success else "failure"

    def _handle_io_type_save_report(self, reported_types):
        if reported_types is None:
            self._finish_io_type_save(
                False, "Could not read the firmware I/O map; the save failed."
            )
            return

        self.currentIOTypeConfiguration = reported_types
        if reported_types != self.ioTypeSaveExpected:
            self._finish_io_type_save(
                False,
                "The firmware I/O map did not match the requested configuration. "
                "The map was not saved to EEPROM.",
            )
            return

        if self.ioTypeSaveState == "verifying_ram":
            self.ioTypeSaveState = "saving"
            self._queue_io_type_save_command("SIO")
        elif self.ioTypeSaveState == "verifying_eeprom":
            self._finish_io_type_save(
                True, "I/O map saved to OctoPrint and firmware EEPROM."
            )

    def IODeviceInitialize(self):
        self.serialConn.reset_input_buffer()
        self.serialConn.reset_output_buffer()
        self.serialConn.write("VC\n".encode())  # request version and compatibility info
        checkingCompatibility = True
        iReadTimeoutCounter = 0
        while checkingCompatibility is True:
            line = self.serialConn.readline()

            if line:
                try:
                    line = line.strip().decode()
                except Exception:
                    pass
                if line[:2] == "VI":
                    self._logger.debug("IO Reported Version as:{}".format(line[3:]))

                elif line[:2] == "CP":
                    self._logger.debug("IO Reported Compatibility as:{}".format(line))
                    if line[3:] != self.plugin.DeviceCompatibleVersion:
                        self._logger.info("IO Reported Compatibility as:{}".format(line))
                        self._logger.info("Required Compatibility is:{}".format(self.plugin.DeviceCompatibleVersion))
                        self.disconnect()
                        self._connected = False
                        self._logger.error("IO Not compatible with this version of SIOPlugin")
                        self._logger.error("Stopping communications to SIO")
                        self.stopCommThreads()
                        self.plugin.IOSWarnings = ("Conneced to encompatible device. Check Comm port setting")
                        self.deviceIsCompatible = False
                    else:  # all good
                        self.deviceIsCompatible = True
                        self.send("IC")  # que up request for IO Count
                        self.plugin.IOSWarnings = ""
                    # no matter what the result is we are done here.
                    checkingCompatibility = False
                elif line[:2] == "OK":
                    self._logger.debug("IO Responded with Ack:{}".format(line))
                elif (line[:2] == "IO" or line[:2] == "RR" or line[:2] == "IT"):
                    # ignore
                    self._logger.debug("Unexpected(valid) Comm during compatibility check:{}".format(line))
                    # Attempt to reset comm and resend VC request
                    # this can be needed for controllers that reset on connect.
                    self._logger.debug("resetting comms resending VC request")
                    self.serialConn.reset_input_buffer()
                    self.serialConn.reset_output_buffer()
                    self.serialConn.write("VC\n".encode())
                elif line[:2] == "DG":
                    # truly ignore
                    self._logger.debug("Unexpected(valid) debug Comm during compatibility check:{}".format(line))
                else:
                    self._logger.debug("Unexpected Comm during compatibility check:{}".format(line))
                    iReadTimeoutCounter = iReadTimeoutCounter + 1
                    self._logger.error("IO readtimeout Count:{}".format(iReadTimeoutCounter))
                    if iReadTimeoutCounter == (self.iReadTimeoutCounterMax / 2):  # Attempt to reset comm and resend VC request
                        self._logger.debug("resetting comms resending VC request")
                        self.serialConn.reset_input_buffer()
                        self.serialConn.reset_output_buffer()
                        self.serialConn.write("VC\n".encode())  # request version and compatibility info

                    if iReadTimeoutCounter > self.iReadTimeoutCounterMax:
                        self.disconnect()
                        self._connected = False
                        self.stopCommThreads()
                        self.plugin.IOSWarnings = ("Conneced to encompatible device. Check Comm port setting")
                        self.deviceIsCompatible = False  # Seems that the device is not responding.
                        checkingCompatibility = False
            else:
                iReadTimeoutCounter = iReadTimeoutCounter + 1
                self._logger.error("IO readtimeout Count:{}".format(iReadTimeoutCounter))

                if iReadTimeoutCounter > self.iReadTimeoutCounterMax:
                    self.deviceIsCompatible = False
                    # Seems that the device is not responding.
                    checkingCompatibility = False

    def disconnect(self):
        if self.ioTypeSaveState is not None:
            self._finish_io_type_save(
                False, "SIO disconnected before the I/O map save completed."
            )
        self.commandQueue = []  # empty command queue
        self._logger.info("cleared Command queue")
        while self.serialConn.is_open:
            self.serialConn.close()
            time.sleep(1)

        self.IOCount = 0
        self._connected = False
        self.plugin.IOStatus = "Disconnected"
        return

    def connect(self):
        try:
            if (str(self._settings.get(["IOPort"])) != "None" and str(self._settings.get(["IOBaudRate"])) != "None"):
                self._logger.info("Connecting...")
                self._logger.info("Port:" + self._settings.get(["IOPort"]))
                self._logger.info("IOBaudRate:" + self._settings.get(["IOBaudRate"]))

                self.serialConn = serial.Serial(
                    self._settings.get(["IOPort"]),
                    int(self._settings.get(["IOBaudRate"])),
                    timeout=1,
                )

                if self.serialConn.is_open:
                    self.commandQueue = []
                    self.ioTypeSyncState = None
                    self.currentIOTypeConfiguration = None
                    self.ioTypeSaveState = None
                    self.ioTypeSaveExpected = None
                    self.ioTypeSaveConfigurations = None
                    self.ioTypeSaveStartedAt = None
                    self.ioTypeSaveQueuedCommands = []
                    self._logger.debug("cleared Command queue")
                    self._connected = True
                    self.IODeviceInitialize()
                    if self.deviceIsCompatible is True:
                        self.plugin.IOStatus = "Connected"
                        self.plugin.IOSWarnings = ""
                        self._logger.debug("Starting read thread...")
                        self.startCommThreads()
                        self.query_io_type_capabilities()
                    else:
                        self.plugin.IOStatus = "SIO device incompatible"
                        self._logger.info("SIO device incompatible")
                        self._connected = False
                else:
                    self.plugin.IOStatus = "Could not open port"
                    self._logger.info("Could not open port")
                    self._connected = False
            else:
                self._logger.info("Connection Information not set. Conneciton to SIO not attempted.")
                self.plugin.IOStatus = "Conn settings error"
                self._connected = False

        except serial.SerialException as err:
            self.commandQueue = []
            self._logger.debug("cleared Command queue")
            self._logger.debug("Connection failed!")
            self._logger.exception("Serial Exception: {}, {}".format(err,type(err)))

        except Exception as err:
            self._logger.exception("Unexpected {}, {}".format(err,type(err)))

    def Update_IOSI(self, value):
        self.send("SI " + value)

    def checkActionIO(self):
        self.checkEStop()
        self.checkFilamentRunOut()

    def checkFilamentRunOut(self):
        if not self._settings.get(["EnableFRSIOPoint"]):
            return

        if (
            int(self._settings.get(["FRSIOPoint"])) >= len(self.plugin.IOCurrent) or int(self._settings.get(["FRSIOPoint"])) < 0
        ):
            self._logger.info("Filament RunOut IO point is out of range.")
            return

        if self._settings.get(["InvertFRSIOPoint"]):
            filamentOut = (self.plugin.IOCurrent[int(self._settings.get(["FRSIOPoint"]))] == "0")
        else:
            filamentOut = (self.plugin.IOCurrent[int(self._settings.get(["FRSIOPoint"]))] == "1")

        if filamentOut:
            if self._printer.is_printing():
                self._logger.info("Detected Filament RunOut")
                self._printer.toggle_pause_print()

    def checkEStop(self):
        estopPushed = None
        if not self._settings.get(["EnableESTIOPoint"]):
            return

        if (
            int(self._settings.get(["ESTIOPoint"])) >= len(self.plugin.IOCurrent) or int(self._settings.get(["ESTIOPoint"])) < 0
        ):
            self._logger.info("E-Stop IO point is out of range.")
            return

        if self._settings.get(["InvertESTIOPoint"]):
            estopPushed = (
                self.plugin.IOCurrent[int(self._settings.get(["ESTIOPoint"]))] == "0"
            )
        else:
            estopPushed = (
                self.plugin.IOCurrent[int(self._settings.get(["ESTIOPoint"]))] == "1"
            )

        if estopPushed:  # estop
            self._printer.commands(["M112"])

    def send(self, data):
        command = "{}\n".format(data).encode()
        self.commandQueue.append(command)
        self._logger.debug("Queueing Command: %s" % data)

    def write_thread(self, serialConnection):
        pauseWasSent = False
        while self.is_connected and self.readThreadStop is False:
            try:
                time.sleep(0.125)
                if (
                    self.ioTypeSaveState is not None
                    and self.ioTypeSaveStartedAt is not None
                    and time.monotonic() - self.ioTypeSaveStartedAt
                    >= IO_TYPE_SAVE_TIMEOUT_SECONDS
                ):
                    self.commandQueue = [
                        queued_command
                        for queued_command in self.commandQueue
                        if queued_command not in self.ioTypeSaveQueuedCommands
                    ]
                    self._finish_io_type_save(
                        False,
                        "Timed out waiting for the firmware to apply and verify the "
                        "I/O map. Check firmware compatibility and the OctoPrint log.",
                    )

                if (
                    self.ioTypeSyncState == "capabilities"
                    and self.ioTypeCapabilityStartedAt is not None
                    and time.monotonic() - self.ioTypeCapabilityStartedAt
                    >= IO_TYPE_CAPABILITY_TIMEOUT_SECONDS
                ):
                    self._fallback_from_missing_io_type_capabilities()

                if self.enableCommandQueue is True and len(self.commandQueue) > 0:
                    self.pauseReadThread = True
                    if len(self.commandQueue) > 1 and pauseWasSent is False:
                        serialConnection.reset_input_buffer()
                        serialConnection.write("EIO\n".encode())
                        command = "EIO-NoPop"
                        pauseWasSent = True
                    else:
                        command = self.commandQueue[0]
                        if (
                            command == b"TC\n"
                            and self.ioTypeCapabilityStartedAt is None
                        ):
                            self.ioTypeCapabilityStartedAt = time.monotonic()
                        serialConnection.write(command)
                        self._logger.debug("SOI Sent:{}".format(command))

                    time.sleep(0.1)
                    line = serialConnection.readline()
                    if line:
                        try:
                            line = line.strip().decode()
                        except Exception:
                            pass
                        self._logger.debug(">IO Responded with:{}".format(line))
                        if line[:2] == "OK" and command != "EIO-NoPop":
                            pcommand = self.commandQueue.pop(0)
                            self._logger.debug("Poped Command: %s" % pcommand)
                            if pcommand in self.ioTypeSaveQueuedCommands:
                                self.ioTypeSaveQueuedCommands.remove(pcommand)
                            if (
                                pcommand.startswith(b"CIO ")
                                and self.ioTypeSaveState == "applying"
                            ):
                                self.ioTypeSaveState = "verifying_ram"
                                self._queue_io_type_save_command("IOT")
                            elif (
                                pcommand == b"SIO\n"
                                and self.ioTypeSaveState == "saving"
                            ):
                                self.ioTypeSaveState = "verifying_eeprom"
                                self._queue_io_type_save_command("IOT")
                            # errorCount = 0
                        elif (
                            command == b"TC\n"
                            and line.startswith("DG:ERR: bad cmnd[TC]")
                        ):
                            self.commandQueue.pop(0)
                            self._handle_io_type_capabilities(None)

                else:
                    if pauseWasSent is True:
                        pauseWasSent = False
                        serialConnection.write("BIO\n".encode())
                        self._logger.debug("SOI Sent:BIO")

                    self.pauseReadThread = False

            except serial.SerialException:
                self.disconnect()
                self._connected = False
                self._logger.error("error reading from USB")
                self.stopCommThreads()

        self._logger.debug("Write Thread: Thread stopped.")

    def read_thread(self, serialConnection):
        # need a short delay here for devices that reboot on connect like the nanno
        time.sleep(1)  # time for write thread to do work.
        errorCount = 0
        self._logger.debug("Read Thread: Starting thread")
        self.enableCommandQueue = False
        while self.readThreadStop is False:
            try:
                if (
                    len(self.commandQueue) == 0 or self.enableCommandQueue is False
                ) and self.pauseReadThread is False:
                    line = serialConnection.readline()
                    if line:
                        try:
                            line = line.strip().decode()
                        except Exception:
                            pass
                        # send line to down streem sub plugins before it is processed here. Note that sub PlugIns alter the line.
                        # this is important because a subplugins must get the line for review. If adding something to the firmware / sub plugin, that will respond to
                        # a subplugin, it should have a prefix with an "XT" as the lead 2 characters. If it does not have a known prefix, it will cause
                        # the error recieved count to raise and might casue a disconnect.
                        self.plugin.serialRecievequeue(line)
                        if line[:2] == "VI":
                            self._logger.debug("IO Reported Version as: {}".format(line))
                            errorCount = 0

                        elif line[:2] == "CP":
                            self._logger.debug("IO Reported Compatibility as: {}".format(line))
                            if line[3:] != self.plugin.DeviceCompatibleVersion:
                                self._logger.info("IO Reported Compatibility as: {}".format(line))
                                self._logger.info("Required Compatibility is: {}".format(self.plugin.DeviceCompatibleVersion))
                                self.disconnect()
                                self._connected = False
                                self._logger.error("IO Not compatible with this version of SIOPlugin")
                                self._logger.error("Stopping communications to SIO")
                                self.stopCommThreads()
                            errorCount = 0

                        elif line[:2] == "IO":
                            self._logger.debug("IO Reported State as: {}".format(line))
                            if (self.plugin.IOCurrent != line[3:]):  # only react to changes. Maybe future have a timeout somewhere for no reports
                                self._logger.info("IO Reported State change as:{}".format(line))
                                self.plugin.IOCurrent = line[3:]
                                self.IOCount = len(self.plugin.IOCurrent)
                                self.checkActionIO()
                                self.plugin.broadCastStateToSubPlugins()  # calls methods in Sub plugins for changed IO state.

                            errorCount = 0

                        elif line[:2] == "OK":
                            self._logger.debug("IO Responded with Ack: {}".format(line))
                            errorCount = 0

                        elif line[:2] == "IC":  # explicit report IO count.
                            self.IOCount = int(line[3:])
                            errorCount = 0

                        elif line[:2] == "RR":  # IO ready for commands
                            self._logger.debug("IO claimed ready for commands: {}".format(line))
                            self.enableCommandQueue = True
                            errorCount = 0

                        elif line[:2] == "IT":  # IO type List
                            self._logger.debug("IO Type list recieved: {}".format(line))
                            reported_types = self._parse_io_type_report(line)
                            if self.ioTypeSaveState in (
                                "verifying_ram",
                                "verifying_eeprom",
                            ):
                                self._handle_io_type_save_report(reported_types)
                            else:
                                self.currentIOTypeConfiguration = reported_types
                                if self.ioTypeSyncState == "reading":
                                    self.ioTypeSyncState = None
                            errorCount = 0

                        elif line.startswith("TC"):
                            if self.ioTypeSyncState == "capabilities":
                                self._handle_io_type_capabilities(
                                    self._parse_io_type_constants(line)
                                )
                            errorCount = 0

                        elif line[:2] == "DG":  # Debug Message
                            self._logger.debug("IO sent debug message: {}".format(line))
                            errorCount = 0
                        elif line[:2] == "FS":  # 4MB with spiffs(1.2MB APP/1.5 SPIFFS) This is expected firmware format
                            self._logger.debug("IO Responded with Firmware information: {}".format(line))
                            errorCount = 0
                        elif line[:2] == "XT":  # this is an extended message set. Liklely from a custom change in the firmware or maybe to support a sub PlugIn
                            self._logger.debug("IO Responded with Extened message response: {}".format(line))
                            errorCount = 0
                        else:
                            self._logger.debug("IO reported an unexpected data line: {}".format(line))  # error?
                            errorCount = errorCount + 1
                            if errorCount > self.iReadTimeoutCounterMax:
                                self.plugin.IOCurrent = ""
                                self.IOCount = 0
                                self.disconnect()
                                self._connected = False
                                self._logger.error("Too many Comm Errors disconnecting IO")
                                self.stopCommThreads()
                                self.plugin.IOStatus = "COMM ERROR"
                else:
                    time.sleep(0.25)  # time for write thread to do work.
            except serial.SerialException:
                self.disconnect()
                self._connected = False
                self._logger.error("Error reading from USB Comm threads stop called.")
                self.stopCommThreads()

        self._logger.debug("Read Thread: Thread stopped.")

    # serialList was copied from util/comm.py in the core of OctoPrint (that unreachabe section is there too. Not sure what its deal is maybe a false pos)
    def serialList(self):
        if os.name == "nt":
            candidates = []
            try:
                key = winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE, "HARDWARE\\DEVICEMAP\\SERIALCOMM"
                )
                i = 0
                while True:
                    portName = winreg.EnumValue(key, i)[1]
                    if not self.isPrinterPort(portName):
                        candidates += [portName]
                    i += 1

            except Exception as err:
                # [22] happens on windows machines. This is normal.
                if err.errno == 22:
                    self._logger.debug("Unexpected(windows OK) {}, {}".format(err,type(err)))
                else:
                    self._logger.exception("Unexpected {}, {}".format(err,type(err)))

                pass
        else:
            candidates = []
            try:
                with os.scandir("/dev") as it:
                    for entry in it:
                        if regex_serial_devices.match(entry.name):
                            if not self.isPrinterPort(entry.path):
                                candidates.append(entry.path)
            except Exception:
                self._logger.exception(
                    "Could not scan /dev for serial ports on the system"
                )

        # additional ports
        additionalPorts = settings().get(["serial", "additionalPorts"])
        if additionalPorts:
            for additional in additionalPorts:
                if not additional == "VIRTUAL":
                    candidates += glob.glob(additional)

        hooks = octoprint.plugin.plugin_manager().get_hooks(
            "octoprint.comm.transport.serial.additional_port_names"
        )
        for name, hook in hooks.items():
            try:
                if not hook(candidates)[0] == "VIRTUAL":
                    candidates += hook(candidates)

            except Exception:
                self._logger.info(
                    "Error while retrieving additional "
                    "serial port names from hook {}".format(name)
                )

        # blacklisted ports
        #blacklistedPorts = settings().get(["serial", "blacklistedPorts"])
        #if blacklistedPorts:
        #    for pattern in settings().get(["serial", "blacklistedPorts"]):
        #        candidates = list(
        #            filter(lambda x: not fnmatch.fnmatch(x, pattern), candidates)
        #        )

        # last used port = first to try, move to start
        prev = settings().get(["serial", "port"])
        if prev in candidates:
            candidates.remove(prev)
            candidates.insert(0, prev)

        return candidates

    def getRealPaths(self, ports):
        self._logger.info("Paths: %s" % ports)
        for index, port in enumerate(ports):
            port = os.path.realpath(port)
            ports[index] = port
        return ports

    def isPrinterPort(self, selected_port):
        if os.name != "nt":
            selected_port = os.path.realpath(selected_port)

        printer_port = self._printer.get_current_connection()[1]
        self._logger.info(
            "Checking is this port: %s the printers connected port?" % selected_port
        )
        self._logger.info("Printer port: %s" % printer_port)
        # because ports usually have a second available one (.tty or .cu)
        printer_port_alt = ""
        if printer_port is None:
            return False
        else:
            if "tty." in printer_port:
                printer_port_alt = printer_port.replace("tty.", "cu.", 1)
            elif "cu." in printer_port:
                printer_port_alt = printer_port.replace("cu.", "tty.", 1)
            self._logger.info("Printer port alt: %s" % printer_port_alt)
            if selected_port == printer_port or selected_port == printer_port_alt:
                return True
            else:
                return False

    def startCommThreads(self):
        if self.readThread is None:
            self.readThreadStop = False
            self.readThread = threading.Thread(
                target=self.read_thread, args=(self.serialConn,)
            )
            self.readThread.daemon = True
            self.readThread.start()

        if self.writeThread is None:
            self.writeThreadStop = False
            self.writeThread = threading.Thread(
                target=self.write_thread, args=(self.serialConn,)
            )
            self.writeThread.daemon = True
            self.writeThread.start()

    def stopCommThreads(self):
        self.readThreadStop = True
        if self.readThread and threading.current_thread() != self.readThread:
            try:
                self.readThread.join()
            except Exception:
                pass

        self.readThread = None

        self.writeThreadStop = True
        if self.writeThread and threading.current_thread() != self.writeThread:
            try:
                self.writeThread.join()
            except Exception:
                pass

        self.writeThread = None

    def is_connected(self):
        return self._connected
