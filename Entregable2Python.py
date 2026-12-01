
import threading
import time
import serial   # pip install pyserial

PORT = '/dev/cu.usbserial-10'


class Tank:
    """Tank level instrument (Arduino + HX711 + pumps) controlled via SCPI."""

    def __init__(self, port, baud=9600):
        self.ser = serial.Serial(port, baud, timeout=5)
        self.lock = threading.Lock()
        # opening the port resets the Arduino; wait until it has tared the scale
        t0 = time.time()
        while time.time() - t0 < 10:
            if self.ser.readline().decode(errors='ignore').strip() == 'READY':
                break
        self.ser.reset_input_buffer()

    def query(self, cmd):
        """Send an SCPI command and return the one-line answer."""
        with self.lock:
            self.ser.write((cmd + '\n').encode())
            return self.ser.readline().decode(errors='ignore').strip()

    # ----- Identification -----
    def identify(self):
        return self.query('*IDN?')

    # ----- Pumps -----
    def fill(self):
        return self.query('PUMP:FILL')

    def empty(self):
        return self.query('PUMP:EMPTY')

    def stop(self):
        return self.query('PUMP:STOP')

    # ----- Scale -----
    def tare(self):
        return self.query('SCAL:TARE')

    def calibrate(self, weight_g):
        """Calibrate with a known weight [g] placed on the scale."""
        return float(self.query(f'SCAL:CAL {weight_g}'))

    def level(self):
        """Current tank level [ml]."""
        return float(self.query('MEAS:LEV?'))

    # ----- Level control (non-blocking) -----
    def set_level(self, ml):
        return self.query(f'LEV:SET {ml}')

    def state(self):
        return self.query('STAT?')

    def close(self):
        self.stop()
        self.ser.close()


def menu(tank):
    options = """
 1) Identify instrument
 2) Fill
 3) Empty
 4) Stop
 5) Tare scale
 6) Calibrate scale
 7) Measure level
 8) Set level (setpoint)
 9) State
 0) Exit"""
    while True:
        print(options)
        op = input('Option: ').strip()
        try:
            if op == '1':
                print(tank.identify())
            elif op == '2':
                print(tank.fill())
            elif op == '3':
                print(tank.empty())
            elif op == '4':
                print(tank.stop())
            elif op == '5':
                input('Leave the empty tank on the scale and press Enter...')
                print(tank.tare())
            elif op == '6':
                w = float(input('Place a known weight and enter its mass [g]: '))
                print('Calibration factor:', tank.calibrate(w))
            elif op == '7':
                print(f'Level: {tank.level():.1f} ml')
            elif op == '8':
                ml = float(input('Setpoint [ml]: '))
                print(tank.set_level(ml))
            elif op == '9':
                print(tank.state())
            elif op == '0':
                tank.close()
                break
            else:
                print('Invalid option')
        except ValueError:
            print('Invalid value or answer')


if __name__ == '__main__':
    menu(Tank(PORT))
