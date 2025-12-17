import serial
from time import sleep
import glob
import argparse
import time
import sys
import threading
from typing import Optional
from enum import Enum

from serial.serialutil import SerialException
from serial.tools import list_ports as serial_list_ports

try:
    from pynput import keyboard
    PYNPUT_AVAILABLE = True
except ImportError:
    PYNPUT_AVAILABLE = False

try:
    import curses
    CURSES_AVAILABLE = True
except ImportError:
    CURSES_AVAILABLE = False

KEYBOARD_AVAILABLE = PYNPUT_AVAILABLE or CURSES_AVAILABLE

# Constants
BAUD_RATE = 115200
DEFAULT_TIMEOUT = 2.0
READY_TIMEOUT = 120.0
RESPONSE_TIMEOUT = 10.0
COMMAND_DELAY = 0.1
MAX_GCODE_SIZE = 4000
ARDUINO_BUFFER_SIZE = 8192

# Monitor mode constants
MONITOR_REFRESH_RATE = 0.1  # 10 Hz display update
MOVEMENT_STEP = 0.005  # meters per keypress (5mm)
MOVEMENT_SPEED = 100  # mm/min for continuous movement

# Terminal colors
ORANGE = '\033[38;5;208m'
RED = '\033[91m'
GREEN = '\033[92m'
YELLOW = '\033[93m'
BLUE = '\033[94m'
MAGENTA = '\033[95m'
CYAN = '\033[96m'
RESET = '\033[0m'
BOLD = '\033[1m'
CLEAR_LINE = '\033[2K'
MOVE_UP = '\033[F'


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
    """Return first detected Arduino serial port, or None."""
    ports = list(serial_list_ports.comports())

    # Prioritize Arduino devices (USB CDC ACM devices like /dev/ttyACM*)
    arduino_ports = [p for p in ports if 'ACM' in p.device or 'Arduino' in p.description]
    if arduino_ports:
        print(f"Found Arduino on {arduino_ports[0].device}: {arduino_ports[0].description}")
        return arduino_ports[0].device

    # Fallback to any USB serial device
    usb_ports = [p for p in ports if 'USB' in p.device or 'ttyUSB' in p.device]
    if usb_ports:
        print(f"Found USB serial on {usb_ports[0].device}: {usb_ports[0].description}")
        return usb_ports[0].device

    # Last resort: return first port (but skip ttyS* which are usually not real devices)
    real_ports = [p for p in ports if 'ttyS' not in p.device]
    if real_ports:
        print(f"Found serial port {real_ports[0].device}: {real_ports[0].description}")
        return real_ports[0].device

    return None


class ArduinoInterface:
    """Interface for communicating with Arduino using G-code over serial."""

    def __init__(self, port: str = '/dev/ttyACM0', baudrate: int = BAUD_RATE,
                 timeout: float = DEFAULT_TIMEOUT, require_startup_message: bool = False) -> None:
        """
        Initialize Arduino serial connection.

        Args:
            port: Serial port path
            baudrate: Communication baud rate
            timeout: Default timeout for serial operations
            require_startup_message: If True, wait for Arduino to send a message on startup.
                                     Set to False if auto-reset is disabled (e.g., GND-RESET capacitor).

        Raises:
            SerialException: If Arduino doesn't respond within timeout (when require_startup_message=True)
        """
        self.timeout = timeout

        # Open port with explicit DTR control
        self.ser = serial.Serial()
        self.ser.port = port
        self.ser.baudrate = baudrate
        self.ser.timeout = timeout
        self.ser.dtr = False  # Start with DTR low
        self.ser.open()

        # Clear any stale data from previous connections
        self.ser.reset_input_buffer()
        self.ser.reset_output_buffer()

        # Try to trigger Arduino reset (may not work if auto-reset is disabled)
        sleep(0.1)
        self.ser.dtr = True
        sleep(0.1)
        self.ser.dtr = False
        sleep(0.1)
        self.ser.dtr = True

        # Brief delay for any reset to complete
        sleep(0.5)

        # Clear buffers again after any reset
        self.ser.reset_input_buffer()
        self.ser.reset_output_buffer()

        if require_startup_message:
            # Wait for initial connection message (Arduino must send something on boot)
            if not self._wait_for_initial_response():
                raise SerialException("Arduino not connected")
            print("Arduino connected (startup message received)")
        else:
            # Assume connection is good - Arduino may already be running (no auto-reset)
            print("Arduino connected (auto-reset disabled, assuming ready)")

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
        bytes_received = 0

        while time.time() < deadline:
            # Check if any data available
            waiting = self.ser.in_waiting
            if waiting > 0:
                bytes_received += waiting

            line = self.ser.readline()
            if not line:
                continue

            received = line.decode('utf-8', errors='ignore').strip()
            if received:
                print(f"Initial device response: {received}")
                return True

        print(f"No initial response from device within timeout. (bytes_received={bytes_received})")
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


class ArmMonitor:
    """
    Real-time monitor for arm status with keyboard control.
    """
    def __init__(self, arduino: ArduinoInterface):
        self.arduino = arduino
        self.running = False
        # Initial position in G-code space (center of drawing area)
        # World coords: X+ = forward (away from base), Y+ = up, Z+ = left
        # Drawing space offset: (0.4, 0, 0.113688) - based on physical constraints
        # Coordinate transform: world = offset + Vector3(gcode.y, gcode.z, -gcode.x)
        # Starting at center: gcode = (0.163, 0.092, 0.10) for world ~(0.492, 0.10, -0.05)
        self.position = {'x': 0.163, 'y': 0.092, 'z': 0.10}  # G-code coordinates in meters
        self.last_serial_data = []
        self.target_angles = {'base': None, 'j1': None, 'j2': None, 'j3': None}
        self.current_angles = {'base': None, 'j1': None, 'j2': None, 'j3': None}
        self.i2c_errors = 0
        self.sensor_errors = 0

        # Keyboard state
        self.keys_pressed = set()
        self.lock = threading.Lock()

    def on_press(self, key):
        """Handle key press events."""
        with self.lock:
            try:
                if hasattr(key, 'char') and key.char:
                    self.keys_pressed.add(key.char.lower())
                elif key == keyboard.Key.space:
                    self.keys_pressed.add('space')
                elif key == keyboard.Key.shift or key == keyboard.Key.shift_l or key == keyboard.Key.shift_r:
                    self.keys_pressed.add('shift')
                elif key == keyboard.Key.up:
                    self.keys_pressed.add('up')
                elif key == keyboard.Key.down:
                    self.keys_pressed.add('down')
                elif key == keyboard.Key.left:
                    self.keys_pressed.add('left')
                elif key == keyboard.Key.right:
                    self.keys_pressed.add('right')
            except AttributeError:
                pass

    def on_release(self, key):
        """Handle key release events."""
        with self.lock:
            try:
                if hasattr(key, 'char') and key.char:
                    self.keys_pressed.discard(key.char.lower())
                elif key == keyboard.Key.space:
                    self.keys_pressed.discard('space')
                elif key == keyboard.Key.shift or key == keyboard.Key.shift_l or key == keyboard.Key.shift_r:
                    self.keys_pressed.discard('shift')
                elif key == keyboard.Key.up:
                    self.keys_pressed.discard('up')
                elif key == keyboard.Key.down:
                    self.keys_pressed.discard('down')
                elif key == keyboard.Key.left:
                    self.keys_pressed.discard('left')
                elif key == keyboard.Key.right:
                    self.keys_pressed.discard('right')

                # ESC or 'q' to quit
                if key == keyboard.Key.esc or (hasattr(key, 'char') and key.char == 'q'):
                    self.running = False
                    return False  # Stop listener
            except AttributeError:
                pass

    def process_movement(self):
        """Process keyboard input and send movement commands."""
        with self.lock:
            keys = self.keys_pressed.copy()

        if not keys:
            return

        # Calculate movement deltas
        dx = dy = dz = 0.0

        # WASD for XY plane
        if 'w' in keys:
            dy += MOVEMENT_STEP
        if 's' in keys:
            dy -= MOVEMENT_STEP
        if 'a' in keys:
            dx -= MOVEMENT_STEP
        if 'd' in keys:
            dx += MOVEMENT_STEP

        # Arrow keys alternative
        if 'up' in keys:
            dy += MOVEMENT_STEP
        if 'down' in keys:
            dy -= MOVEMENT_STEP
        if 'left' in keys:
            dx -= MOVEMENT_STEP
        if 'right' in keys:
            dx += MOVEMENT_STEP

        # Space for up (Z+), Shift for down (Z-)
        if 'space' in keys:
            dz += MOVEMENT_STEP
        if 'shift' in keys:
            dz -= MOVEMENT_STEP

        # Update position and send G-code if any movement
        if dx != 0 or dy != 0 or dz != 0:
            self.position['x'] += dx
            self.position['y'] += dy
            self.position['z'] += dz

            # Send G0 (rapid move) command
            gcode = f"G0 X{self.position['x']:.2f} Y{self.position['y']:.2f} Z{self.position['z']:.2f} F{MOVEMENT_SPEED}"
            try:
                # Non-blocking send - just write directly without waiting
                self.arduino.ser.write((gcode + '\n').encode('utf-8'))
                self.arduino.ser.flush()
            except Exception as e:
                pass  # Ignore errors in monitor mode

    def read_serial_data(self):
        """Non-blocking read of serial data from Arduino."""
        try:
            while self.arduino.ser.in_waiting > 0:
                line = self.arduino.ser.readline().decode('utf-8', errors='ignore').strip()
                if line:
                    self.last_serial_data.append(line)
                    # Keep only last 10 lines
                    if len(self.last_serial_data) > 10:
                        self.last_serial_data.pop(0)

                    # Parse for target joint angles (from IK)
                    if line.startswith('TARGET:'):
                        if 'IK_FAILED' in line:
                            self.target_angles = {'base': 'FAIL', 'j1': 'FAIL', 'j2': 'FAIL', 'j3': 'FAIL'}
                        else:
                            # Parse format: "TARGET: Base=X J1=Y J2=Z J3=W"
                            parts = line.replace('TARGET:', '').split()
                            for part in parts:
                                if '=' in part:
                                    key, val = part.split('=')
                                    try:
                                        if key == 'Base':
                                            self.target_angles['base'] = float(val)
                                        elif key == 'J1':
                                            self.target_angles['j1'] = float(val)
                                        elif key == 'J2':
                                            self.target_angles['j2'] = float(val)
                                        elif key == 'J3':
                                            self.target_angles['j3'] = float(val)
                                    except ValueError:
                                        pass

                    # Parse for current joint angles (measured)
                    if line.startswith('CURRENT:'):
                        if 'N/A' in line:
                            self.current_angles = {'base': 'N/A', 'j1': 'N/A', 'j2': 'N/A', 'j3': 'N/A'}
                        else:
                            # Parse format: "CURRENT: Base=X J1=Y J2=Z J3=W"
                            parts = line.replace('CURRENT:', '').split()
                            for part in parts:
                                if '=' in part:
                                    key, val = part.split('=')
                                    try:
                                        if key == 'Base':
                                            self.current_angles['base'] = float(val)
                                        elif key == 'J1':
                                            self.current_angles['j1'] = float(val)
                                        elif key == 'J2':
                                            self.current_angles['j2'] = float(val)
                                        elif key == 'J3':
                                            self.current_angles['j3'] = float(val)
                                    except ValueError:
                                        pass

                    # Parse for error indicators
                    if 'I2C' in line or 'error' in line.lower():
                        self.i2c_errors += 1
                    if 'sensor' in line.lower() and 'error' in line.lower():
                        self.sensor_errors += 1
        except Exception:
            pass  # Ignore errors

    def display_status(self):
        """Display current arm status in terminal."""
        # Clear previous display (move cursor up and clear lines)
        print('\033[H\033[J', end='')  # Clear screen and move to top

        # Header
        print(f"{BOLD}{CYAN}╔══════════════════════════════════════════════════════════════╗{RESET}")
        print(f"{BOLD}{CYAN}║{RESET}  {BOLD}HYDRAWLICS ARM MONITOR{RESET}                                  {BOLD}{CYAN}║{RESET}")
        print(f"{BOLD}{CYAN}╚══════════════════════════════════════════════════════════════╝{RESET}\n")

        # Calculate world position from G-code position
        # Transform: world = offset + Vector3(gcode.y, gcode.z, -gcode.x)
        # Offset: (0.4, 0, 0.113688) - based on physical constraints
        world_x = 0.4 + self.position['y']
        world_y = 0.0 + self.position['z']
        world_z = 0.113688 + (-self.position['x'])

        # Position display (show world position in mm)
        print(f"{BOLD}World Position:{RESET}")
        print(f"  {BLUE}X:{RESET} {world_x*1000:>8.2f} mm   {GREEN}Y:{RESET} {world_y*1000:>8.2f} mm   {MAGENTA}Z:{RESET} {world_z*1000:>8.2f} mm")
        print(f"{BOLD}G-Code Position:{RESET}")
        print(f"  {BLUE}X:{RESET} {self.position['x']*1000:>8.2f} mm   {GREEN}Y:{RESET} {self.position['y']*1000:>8.2f} mm   {MAGENTA}Z:{RESET} {self.position['z']*1000:>8.2f} mm\n")

        # Error counters
        error_color = RED if (self.i2c_errors > 0 or self.sensor_errors > 0) else GREEN
        print(f"{BOLD}Error Statistics:{RESET}")
        print(f"  I2C Errors:    {error_color}{self.i2c_errors:>4d}{RESET}")
        print(f"  Sensor Errors: {error_color}{self.sensor_errors:>4d}{RESET}\n")

        # Serial data stream (last 10 lines)
        print(f"{BOLD}Arduino Output:{RESET}")
        print(f"{YELLOW}{'─' * 60}{RESET}")
        for line in self.last_serial_data[-8:]:  # Show last 8 lines
            # Color code based on content
            if 'error' in line.lower() or 'ERR' in line:
                print(f"{RED}{line}{RESET}")
            elif 'OK' in line or 'Ready' in line:
                print(f"{GREEN}{line}{RESET}")
            else:
                print(f"{line}")
        print(f"{YELLOW}{'─' * 60}{RESET}\n")

        # Controls help
        print(f"{BOLD}Controls:{RESET}")
        print(f"  {CYAN}WASD{RESET} / {CYAN}Arrow Keys{RESET}: Move XY plane")
        print(f"  {CYAN}Space{RESET}: Move Up (Z+)   {CYAN}Shift{RESET}: Move Down (Z-)")
        print(f"  {CYAN}Q{RESET} / {CYAN}ESC{RESET}: Quit")
        print(f"\n{YELLOW}Movement step: {MOVEMENT_STEP*1000:.1f} mm @ {MOVEMENT_SPEED} mm/min{RESET}")

    def run(self):
        """Main monitor loop (pynput version)."""
        if not PYNPUT_AVAILABLE:
            print(f"{RED}Error: pynput library not available.{RESET}")
            print("Install with: pip install pynput")
            return

        self.running = True

        # Start keyboard listener in background thread
        listener = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)
        listener.start()

        print("\n" * 25)  # Clear screen with newlines

        try:
            while self.running:
                self.read_serial_data()
                self.process_movement()
                self.display_status()
                sleep(MONITOR_REFRESH_RATE)

        except KeyboardInterrupt:
            pass
        finally:
            listener.stop()
            print(f"\n{GREEN}Monitor stopped.{RESET}")

    def run_curses(self, stdscr):
        """Main monitor loop (curses version for Wayland compatibility)."""
        # Setup curses
        curses.curs_set(0)  # Hide cursor
        stdscr.nodelay(1)   # Non-blocking input
        stdscr.timeout(50)  # 50ms timeout for getch()

        # Enable immediate mode on Arduino for responsive keyboard control
        try:
            self.arduino.ser.write(b"M1000\n")
            self.arduino.ser.flush()
            sleep(0.1)  # Give Arduino time to process
        except Exception:
            pass

        self.running = True

        # Start background thread to read Arduino responses
        def read_loop():
            while self.running:
                self.read_serial_data()
                sleep(0.05)

        reader_thread = threading.Thread(target=read_loop, daemon=True)
        reader_thread.start()

        try:
            while self.running:
                # Draw UI
                stdscr.clear()
                height, width = stdscr.getmaxyx()

                # Calculate world position from G-code position
                world_x = 0.4 + self.position['y']
                world_y = 0.0 + self.position['z']
                world_z = 0.113688 + (-self.position['x'])

                # Header
                y = 0
                title = "HYDRAWLICS ARM MONITOR (3D Control)"
                stdscr.addstr(y, (width - len(title)) // 2, title, curses.A_BOLD)
                y += 2

                # World Position
                stdscr.addstr(y, 2, "World Position:", curses.A_BOLD)
                y += 1
                stdscr.addstr(y, 4, f"X: {world_x*1000:>8.2f} mm   Y: {world_y*1000:>8.2f} mm   Z: {world_z*1000:>8.2f} mm")
                y += 1

                # G-Code Position
                stdscr.addstr(y, 2, "G-Code Position:", curses.A_BOLD)
                y += 1
                stdscr.addstr(y, 4, f"X: {self.position['x']*1000:>8.2f} mm   Y: {self.position['y']*1000:>8.2f} mm   Z: {self.position['z']*1000:>8.2f} mm")
                y += 2

                # Target Joint Angles (IK)
                stdscr.addstr(y, 2, "Target Angles (IK):", curses.A_BOLD)
                y += 1
                tbase_str = f"{self.target_angles['base']:.1f}°" if isinstance(self.target_angles['base'], float) else (self.target_angles['base'] or '---')
                tj1_str = f"{self.target_angles['j1']:.1f}°" if isinstance(self.target_angles['j1'], float) else (self.target_angles['j1'] or '---')
                tj2_str = f"{self.target_angles['j2']:.1f}°" if isinstance(self.target_angles['j2'], float) else (self.target_angles['j2'] or '---')
                tj3_str = f"{self.target_angles['j3']:.1f}°" if isinstance(self.target_angles['j3'], float) else (self.target_angles['j3'] or '---')
                stdscr.addstr(y, 4, f"Base: {tbase_str:>8s}   J1: {tj1_str:>8s}   J2: {tj2_str:>8s}   J3: {tj3_str:>8s}")
                y += 1

                # Current Joint Angles (Measured)
                stdscr.addstr(y, 2, "Current Angles (Encoders):", curses.A_BOLD)
                y += 1
                cbase_str = f"{self.current_angles['base']:.1f}°" if isinstance(self.current_angles['base'], float) else (self.current_angles['base'] or '---')
                cj1_str = f"{self.current_angles['j1']:.1f}°" if isinstance(self.current_angles['j1'], float) else (self.current_angles['j1'] or '---')
                cj2_str = f"{self.current_angles['j2']:.1f}°" if isinstance(self.current_angles['j2'], float) else (self.current_angles['j2'] or '---')
                cj3_str = f"{self.current_angles['j3']:.1f}°" if isinstance(self.current_angles['j3'], float) else (self.current_angles['j3'] or '---')
                stdscr.addstr(y, 4, f"Base: {cbase_str:>8s}   J1: {cj1_str:>8s}   J2: {cj2_str:>8s}   J3: {cj3_str:>8s}")
                y += 2

                # Error counters
                stdscr.addstr(y, 2, "Error Statistics:", curses.A_BOLD)
                y += 1
                stdscr.addstr(y, 4, f"I2C Errors: {self.i2c_errors:>4d}   Sensor Errors: {self.sensor_errors:>4d}")
                y += 2

                # Arduino output
                stdscr.addstr(y, 2, "Arduino Output:", curses.A_BOLD)
                y += 1
                for line in self.last_serial_data[-8:]:
                    if y < height - 6:
                        stdscr.addstr(y, 4, line[:width-6])
                        y += 1

                # Controls
                y = height - 4
                stdscr.addstr(y, 2, "Controls:", curses.A_BOLD)
                y += 1
                stdscr.addstr(y, 4, "WASD: XY plane | Arrow Up/Down: Z axis | Q/ESC: Quit")
                y += 1
                stdscr.addstr(y, 4, f"Movement step: {MOVEMENT_STEP*1000:.1f} mm @ {MOVEMENT_SPEED} mm/min")

                stdscr.refresh()

                # Get key press
                try:
                    key = stdscr.getch()
                except:
                    key = -1

                if key == -1:
                    continue

                # Process key
                dx = dy = dz = 0.0

                if key == 27 or key == ord('q') or key == ord('Q'):  # ESC or Q
                    self.running = False
                    break
                # WASD for XY plane only
                elif key == ord('w') or key == ord('W'):
                    dy += MOVEMENT_STEP
                elif key == ord('s') or key == ord('S'):
                    dy -= MOVEMENT_STEP
                elif key == ord('a') or key == ord('A'):
                    dx -= MOVEMENT_STEP
                elif key == ord('d') or key == ord('D'):
                    dx += MOVEMENT_STEP
                # Arrow keys for Z axis (up/down)
                elif key == curses.KEY_UP:
                    dz += MOVEMENT_STEP
                elif key == curses.KEY_DOWN:
                    dz -= MOVEMENT_STEP

                # Send movement command
                if dx != 0 or dy != 0 or dz != 0:
                    self.position['x'] += dx
                    self.position['y'] += dy
                    self.position['z'] += dz

                    gcode = f"G0 X{self.position['x']:.2f} Y{self.position['y']:.2f} Z{self.position['z']:.2f} F{MOVEMENT_SPEED}"
                    try:
                        self.arduino.ser.write((gcode + '\n').encode('utf-8'))
                        self.arduino.ser.flush()
                    except Exception:
                        pass

        except KeyboardInterrupt:
            pass
        finally:
            self.running = False


def run_monitor_mode(port: str):
    """Run interactive monitor mode."""
    try:
        with ArduinoInterface(port=port, timeout=0.1) as arduino:
            monitor = ArmMonitor(arduino)

            # Prefer curses (works on Wayland), fallback to pynput
            if CURSES_AVAILABLE:
                print("Starting monitor in curses mode (Wayland-compatible)...")
                curses.wrapper(monitor.run_curses)
            elif PYNPUT_AVAILABLE:
                print("Starting monitor in pynput mode...")
                monitor.run()
            else:
                print(f"{RED}Error: No keyboard library available.{RESET}")
                print("Install either:")
                print("  - curses (usually pre-installed on Linux)")
                print("  - pynput: pip install pynput")
                exit(1)

    except SerialException as e:
        print(f"{RED}Serial error: {e}{RESET}")
        exit(1)
    except KeyboardInterrupt:
        print(f"\n{YELLOW}Monitor interrupted by user.{RESET}")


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
            # Skip empty lines, semicolon comments, and parenthesis comments
            if not s or s.startswith(';') or s.startswith('('):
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
    parser = argparse.ArgumentParser(description="Arduino interface for Hydrawlics robotic arm")
    parser.add_argument("--port", type=str, default=None,
                        help="Serial port to connect to (e.g., /dev/ttyACM0 or COM3)")
    parser.add_argument("--gcode_file", type=str, default=None,
                        help="Path to the G-code file to send")
    parser.add_argument("--monitor", action="store_true",
                        help="Run interactive monitor mode with keyboard control")
    args = parser.parse_args()

    # Auto-detect port if not provided
    port_to_use = args.port or detect_serial_port()
    if port_to_use is None:
        print("No serial ports found. Specify --port COMx or connect device and try again.")
        exit(1)
    print(f"Using serial port: {port_to_use}")

    # Monitor mode
    if args.monitor:
        run_monitor_mode(port_to_use)
        return

    # G-code file mode (original functionality)
    # Find G-code file
    if args.gcode_file:
        gcode_file = args.gcode_file
    else:
        gcode_files = find_gcode_files()
        gcode_file = gcode_files[0]
        if len(gcode_files) > 1:
            print(f"Found {len(gcode_files)} G-code files, using: {gcode_file}")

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