import ctypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sys
import threading
from urllib.parse import parse_qs, urlparse

# USB HID Relay Controller (DCTTECH VID: 0x16c0, PID: 0x05df)
VID = 0x16C0
PID = 0x05DF
CMD_ON = 0xFF
CMD_OFF = 0xFD
_HID_LOCK = threading.Lock()


def _win_find_devices():
    from ctypes import wintypes

    setupapi = ctypes.windll.setupapi
    hid = ctypes.windll.hid

    class GUID(ctypes.Structure):
        _fields_ = [
            ('Data1', wintypes.DWORD),
            ('Data2', wintypes.WORD),
            ('Data3', wintypes.WORD),
            ('Data4', ctypes.c_ubyte * 8),
        ]

    class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [
            ('cbSize', wintypes.DWORD),
            ('InterfaceClassGuid', GUID),
            ('Flags', wintypes.DWORD),
            ('Reserved', ctypes.c_void_p),
        ]

    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GUID), wintypes.DWORD, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA)
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA), ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p
    ]
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

    guid = GUID()
    hid.HidD_GetHidGuid(ctypes.byref(guid))
    dev_info = setupapi.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, 0x12)
    if not dev_info or dev_info == ctypes.c_void_p(-1).value:
        return []

    paths = []
    iface_data = SP_DEVICE_INTERFACE_DATA()
    iface_data.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
    detail_cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
    target = f'vid_{VID:04x}&pid_{PID:04x}'

    try:
        idx = 0
        while setupapi.SetupDiEnumDeviceInterfaces(dev_info, None, ctypes.byref(guid), idx, ctypes.byref(iface_data)):
            idx += 1
            req = wintypes.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(dev_info, ctypes.byref(iface_data), None, 0, ctypes.byref(req), None)
            if req.value == 0:
                continue
            buf = ctypes.create_string_buffer(req.value)
            ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = detail_cb_size
            if setupapi.SetupDiGetDeviceInterfaceDetailW(dev_info, ctypes.byref(iface_data), buf, req, None, None):
                path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                if target in path.lower():
                    paths.append(path)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(dev_info)

    return paths


def _win_open(path):
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p
    ]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel32.CreateFileW(path, 0xC0000000, 3, None, 3, 0, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise OSError(f"Failed to open HID device (WinError {kernel32.GetLastError()})")
    return handle


def _win_read_info(handle):
    from ctypes import wintypes

    hid = ctypes.windll.hid
    kernel32 = ctypes.windll.kernel32
    hid.HidD_GetProductString.restype = wintypes.BOOLEAN
    hid.HidD_GetProductString.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
    hid.HidD_GetFeature.restype = wintypes.BOOLEAN
    hid.HidD_GetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]

    wbuf = ctypes.create_unicode_buffer(128)
    product = wbuf.value if hid.HidD_GetProductString(handle, wbuf, 256) else 'USBRelay'

    fbuf = (ctypes.c_ubyte * 9)()
    if not hid.HidD_GetFeature(handle, fbuf, 9):
        raise OSError(f"HidD_GetFeature failed (WinError {kernel32.GetLastError()})")

    serial = bytes(fbuf[1:6]).split(b'\x00', 1)[0].decode('ascii', errors='ignore')
    state_mask = fbuf[8]
    return product, serial, state_mask


def _win_send_command(channel, state):
    from ctypes import wintypes

    hid = ctypes.windll.hid
    kernel32 = ctypes.windll.kernel32
    hid.HidD_SetFeature.restype = wintypes.BOOLEAN
    hid.HidD_SetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]

    paths = _win_find_devices()
    if not paths:
        raise RuntimeError(f"USB Relay hardware not found (VID: {hex(VID)}, PID: {hex(PID)})")

    handle = _win_open(paths[0])
    try:
        cmd = CMD_ON if state == 'on' else CMD_OFF
        report = (ctypes.c_ubyte * 9)(0x00, cmd, channel, 0, 0, 0, 0, 0, 0)
        if not hid.HidD_SetFeature(handle, report, 9):
            raise OSError(f"HidD_SetFeature failed (WinError {kernel32.GetLastError()})")
        return _win_read_info(handle)
    finally:
        kernel32.CloseHandle(handle)


def _posix_send_command(channel, state):
    import hid

    device = hid.device()
    device.open(VID, PID)
    try:
        cmd = CMD_ON if state == 'on' else CMD_OFF
        device.send_feature_report([0x00, cmd, channel, 0, 0, 0, 0, 0, 0])
        report = device.get_feature_report(0x00, 9)
        serial = bytes(report[1:6]).split(b'\x00', 1)[0].decode('ascii', errors='ignore') if len(report) >= 6 else ''
        state_mask = report[8] if len(report) >= 9 else 0
        return device.get_product_string() or 'USBRelay', serial, state_mask
    finally:
        device.close()


def get_status():
    with _HID_LOCK:
        if sys.platform == 'win32':
            paths = _win_find_devices()
            if not paths:
                raise RuntimeError(f"USB Relay not detected (VID: {hex(VID)}, PID: {hex(PID)})")
            handle = _win_open(paths[0])
            try:
                return _win_read_info(handle)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        import hid
        device = hid.device()
        device.open(VID, PID)
        try:
            report = device.get_feature_report(0x00, 9)
            product = device.get_product_string() or 'USBRelay'
            serial = bytes(report[1:6]).split(b'\x00', 1)[0].decode('ascii', errors='ignore') if len(report) >= 6 else ''
            state_mask = report[8] if len(report) >= 9 else 0
            return product, serial, state_mask
        finally:
            device.close()


def execute_relay(channel, state):
    if channel < 1 or channel > 16:
        raise ValueError("Channel must be between 1 and 16")
    if state not in ('on', 'off'):
        raise ValueError("State must be 'on' or 'off'")

    with _HID_LOCK:
        if sys.platform == 'win32':
            return _win_send_command(channel, state)
        return _posix_send_command(channel, state)


def print_status():
    product, serial, state_mask = get_status()
    print(f"CONNECTED: {product} (Serial: {serial}, Mask: {bin(state_mask)})")


def send_relay_command(channel, state):
    try:
        product, serial, state_mask = execute_relay(channel, state)
        print(f"SUCCESS: {product} ({serial}) Channel {channel} turned {state.upper()} [mask={hex(state_mask)}]")
    except Exception as e:
        print(f"ERROR: Failed to communicate with Relay: {e}")
        sys.exit(1)


class _RelayBridgeHandler(BaseHTTPRequestHandler):
    def _send_json(self, code, payload):
        body = json.dumps(payload).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/status':
            try:
                product, serial, state_mask = get_status()
                self._send_json(200, {'ok': True, 'product': product, 'serial': serial, 'mask': state_mask})
            except Exception as e:
                self._send_json(500, {'ok': False, 'error': str(e)})
            return
        self._send_json(404, {'ok': False, 'error': 'Not found'})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != '/relay':
            self._send_json(404, {'ok': False, 'error': 'Not found'})
            return

        length = int(self.headers.get('Content-Length', '0') or '0')
        raw = self.rfile.read(length).decode('utf-8', errors='ignore') if length > 0 else ''
        params = {}
        if 'application/json' in (self.headers.get('Content-Type') or '').lower():
            try:
                params = json.loads(raw or '{}')
            except Exception:
                params = {}
        else:
            qs = parse_qs(raw)
            params = {k: v[0] for k, v in qs.items() if v}

        if not params and parsed.query:
            qs = parse_qs(parsed.query)
            params = {k: v[0] for k, v in qs.items() if v}

        try:
            channel = int(params.get('channel', 0))
            state = str(params.get('state', '')).lower()
            product, serial, state_mask = execute_relay(channel, state)
            self._send_json(200, {
                'ok': True,
                'product': product,
                'serial': serial,
                'channel': channel,
                'state': state,
                'mask': state_mask,
            })
        except Exception as e:
            self._send_json(500, {'ok': False, 'error': str(e)})


def serve(port=18080):
    server = ThreadingHTTPServer(('127.0.0.1', port), _RelayBridgeHandler)
    print(f"Relay HID Bridge listening on http://127.0.0.1:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1].lower() == 'serve':
        port = int(sys.argv[2]) if len(sys.argv) >= 3 else 18080
        serve(port)
        sys.exit(0)

    if len(sys.argv) == 2 and sys.argv[1].lower() == 'status':
        try:
            print_status()
        except Exception as e:
            print(f"ERROR: {e}")
            sys.exit(1)
        sys.exit(0)

    if len(sys.argv) < 3:
        print("Usage: python relay_controller.py <channel_number> <on/off> | status | serve [port]")
        sys.exit(1)

    try:
        channel = int(sys.argv[1])
        state = sys.argv[2].lower()

        if state not in ['on', 'off']:
            print("State must be 'on' or 'off'")
            sys.exit(1)

        send_relay_command(channel, state)
    except ValueError:
        print("Channel must be an integer")
        sys.exit(1)
