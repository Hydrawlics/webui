import serial
from time import sleep
import glob
import argparse
import time
from typing import Optional
from enum import Enum

from serial.serialutil import SerialException
from serial.tools import list_ports as serial_list_ports

# Constants
BAUD_RATE = 115200
DEFAULT_TIMEOUT = 2.0
READY_TIMEOUT = 120.0
RESPONSE_TIMEOUT = 10.0
COMMAND_DELAY = 0.1
MAX_GCODE_SIZE = 4000
ARDUINO_BUFFER_SIZE = 8192

# Terminal colors
ORANGE = '\033[38;5;208m'
RESET = '\033[0m'


class Protocol(str, Enum):
    """
    Serial communication protocol keywords.
    Must match Arduino SerialCom.h/cpp exactly.
    """
    CONNECTED = "Connected"
    READY = "Ready"
    OK = "OK"
    ERR = "ERR"


def checksum(string: str | bytes) -> int:
    """Calculate XOR checksum of a string or bytes."""
    csum = 0
    for c in string:
        csum ^= c
    return csum


def find_gcode_files() -> list[str]:
    """Find all G-code files in the current directory."""
    gcode_files = glob.glob("*.gcode")
    if not gcode_files:
        print("No G-code files found in current directory.")
        exit(1)
    return gcode_files


def detect_serial_port() -> Optional[str]:
    """Return first detected serial port (Windows COMx or Unix tty), or None."""
    ports = [p.device for p in serial_list_ports.comports()]
    return ports[0] if ports else None


class ArduinoInterface:
    """Interface for communicating with Arduino using G-code over serial."""

    def __init__(self, port: str = '/dev/ttyACM0', baudrate: int = BAUD_RATE,
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        """
        Initialize Arduino serial connection.

        Args:
            port: Serial port path
            baudrate: Communication baud rate
            timeout: Default timeout for serial operations

        Raises:
            SerialException: If Arduino doesn't respond within timeout
        """
        self.timeout = timeout
        self.ser = serial.Serial(port, baudrate, dsrdtr=False, rtscts=False, timeout=timeout)

        # Wait for Arduino to reset
        sleep(2)

        # Wait for initial connection message
        if not self._wait_for_initial_response():
            raise SerialException("Arduino not connected")

        print("Arduino connected")

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit; ensure serial port is closed."""
        self.close()

    def close(self) -> None:
        """Close the serial connection."""
        if self.ser and self.ser.is_open:
            self.ser.close()

    def _wait_for_initial_response(self) -> bool:
        """
        Wait for any initial response from Arduino to confirm connection.

        Returns:
            True if response received, False otherwise
        """
        deadline = time.time() + self.timeout

        while time.time() < deadline:
            line = self.ser.readline()
            if not line:
                continue

            received = line.decode('utf-8', errors='ignore').strip()
            if received:
                print(f"Initial device response: {received}")
                return True

        print("No initial response from device within timeout.")
        return False

    def _read_response(self, timeout: float) -> Optional[str]:
        """
        Read a single response line from Arduino.

        Args:
            timeout: Time to wait for response

        Returns:
            Decoded response string or None if timeout
        """
        deadline = time.time() + timeout

        while time.time() < deadline:
            line = self.ser.readline()
            if not line:
                continue

            return line.decode('utf-8', errors='ignore').strip()

        return None

    def wait_for_ready(self, timeout: float = READY_TIMEOUT) -> bool:
        """
        Wait for Arduino to signal ready state.

        Args:
            timeout: Maximum time to wait for ready signal

        Returns:
            True if ready signal received, False on timeout
        """
        deadline = time.time() + timeout

        while time.time() < deadline:
            response = self._read_response(timeout=deadline - time.time())
            if not response:
                continue

            print(f"Received: {response}")

            # Check for ready/ok signals
            if Protocol.READY in response or Protocol.OK in response:
                return True

        return False

    def send_gcode(self, gcode: str) -> bool:
        """
        Send a G-code line to Arduino and verify checksum.

        Args:
            gcode: G-code command to send

        Returns:
            True if command sent and acknowledged successfully, False otherwise
        """
        # Wait for Arduino to be ready
        if not self.wait_for_ready():
            print("Arduino not ready to receive G-code.")
            return False

        # Prepare G-code line
        gcode_trimmed = gcode.strip()
        gcode_trimmed_bytes = gcode_trimmed.encode('utf-8')
        gcode_bytes = gcode_trimmed_bytes + b'\n'

        # Warn if approaching buffer limit
        if len(gcode_bytes) > MAX_GCODE_SIZE:
            print(f"{ORANGE}Warning: {RESET}G-code is approaching Arduino memory limit! "
                  f"{len(gcode_bytes)}/{ARDUINO_BUFFER_SIZE} bytes")
            print("\tReduce length if you encounter checksum mismatch")

        # Calculate and send
        local_checksum = checksum(gcode_trimmed_bytes)
        print(f"Sending {len(gcode_bytes)} bytes, checksum {local_checksum}:")
        self.ser.write(gcode_bytes)
        self.ser.flush()

        # Wait for acknowledgment with checksum
        rec_checksum = self._wait_for_acknowledgment()

        # Verify checksum
        print(f"{local_checksum} == {rec_checksum}: ", end="")
        if rec_checksum == local_checksum:
            print("Checksum OK")
            return True
        else:
            print("Checksum mismatch!" if rec_checksum != -1 else "No acknowledgment received!")
            return False

    def _wait_for_acknowledgment(self) -> int:
        """
        Wait for OK response with checksum from Arduino.

        Returns:
            Received checksum value, or -1 if not received
        """
        deadline = time.time() + RESPONSE_TIMEOUT

        while time.time() < deadline:
            response = self._read_response(timeout=deadline - time.time())
            if not response:
                continue

            print(f"Received: {response}")

            # Check for OK response with checksum
            if response.startswith(Protocol.OK):
                parts = response.split()
                if len(parts) > 1:
                    try:
                        return int(parts[-1])
                    except ValueError:
                        continue

            # Ignore intermediate ready messages while waiting for OK
            if Protocol.READY in response:
                continue

        return -1


def send_gcode_file(arduino: ArduinoInterface, filepath: str) -> bool:
    """
    Send entire G-code file to Arduino line by line.

    Args:
        arduino: ArduinoInterface instance
        filepath: Path to G-code file

    Returns:
        True if all lines sent successfully, False otherwise
    """
    with open(filepath, 'r') as f:
        lines = []
        for raw in f:
            s = raw.strip()
            # Skip empty lines and comments
            if not s or s.startswith(';'):
                continue
            lines.append(s)

    print(f"Sending {len(lines)} G-code lines...")

    for i, line in enumerate(lines, 1):
        print(f"\n[{i}/{len(lines)}] {line}")
        if not arduino.send_gcode(line):
            print(f"Failed to send G-code line: {line}")
            return False
        sleep(COMMAND_DELAY)

    return True


def main() -> None:
    """Main entry point for command-line usage."""
    parser = argparse.ArgumentParser(description="Send G-code files to Arduino over serial")
    parser.add_argument("--port", type=str, default=None,
                        help="Serial port to connect to (e.g., /dev/ttyACM0 or COM3)")
    parser.add_argument("--gcode_file", type=str, default=None,
                        help="Path to the G-code file to send")
    args = parser.parse_args()

    # Find G-code file
    if args.gcode_file:
        gcode_file = args.gcode_file
    else:
        gcode_files = find_gcode_files()
        gcode_file = gcode_files[0]
        if len(gcode_files) > 1:
            print(f"Found {len(gcode_files)} G-code files, using: {gcode_file}")

    # Auto-detect port if not provided
    port_to_use = args.port or detect_serial_port()
    if port_to_use is None:
        print("No serial ports found. Specify --port COMx or connect device and try again.")
        exit(1)
    print(f"Using serial port: {port_to_use}")

    # Send G-code file
    try:
        with ArduinoInterface(port=port_to_use) as arduino:
            if send_gcode_file(arduino, gcode_file):
                print("\nG-code file sent successfully.")
            else:
                print("\nG-code file transfer aborted.")
                exit(1)

    except SerialException as e:
        print(f"Serial error: {e}")
        exit(1)
    except FileNotFoundError:
        print(f"G-code file '{gcode_file}' not found.")
        exit(1)
    except KeyboardInterrupt:
        print("\nTransfer interrupted by user.")
        exit(1)


if __name__ == "__main__":
    main()