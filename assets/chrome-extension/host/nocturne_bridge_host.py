#!/usr/bin/python3
"""Nocturne's native messaging helper. Chrome starts it for the Nocturne extension only (the manifest's
allowed_origins), and it relays each message to the running Nocturne over its local socket, one JSON line each way.
Standard library only."""
import json
import os
from pathlib import Path
import socket
import struct
import sys
import threading

OUT = threading.Lock()


def socket_path():
    if os.environ.get('NOCTURNE_BRIDGE_SOCKET'):
        return Path(os.environ['NOCTURNE_BRIDGE_SOCKET'])
    config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
    return config / 'nocturne' / 'bridge.sock'


def write(message):
    """One message to Chrome: a 4-byte native-order length, then the JSON."""
    data = json.dumps(message, ensure_ascii=False).encode()
    with OUT:
        sys.stdout.buffer.write(struct.pack('=I', len(data)) + data)
        sys.stdout.buffer.flush()


def read():
    header = sys.stdin.buffer.read(4)
    if len(header) < 4:
        return None  # Chrome closed the panel.
    size = struct.unpack('=I', header)[0]
    return json.loads(sys.stdin.buffer.read(size))


class Link:
    """The socket to Nocturne, opened on the first message and again after Nocturne restarts."""

    def __init__(self):
        self.sock = None

    def send(self, message):
        if self.sock is None:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(str(socket_path()))
            self.sock = sock
            threading.Thread(target=self.relay, args=(sock,), daemon=True).start()
        self.sock.sendall((json.dumps(message, ensure_ascii=False) + '\n').encode())

    def relay(self, sock):
        try:
            with sock.makefile('r', encoding='utf-8', errors='replace') as reader:
                for line in reader:
                    try:
                        write(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        if self.sock is sock:
            self.sock = None
            write({'event': 'offline'})


def main():
    link = Link()
    while True:
        try:
            message = read()
        except ValueError:
            continue
        if message is None:
            return
        if not isinstance(message, dict):
            continue
        try:
            link.send(message)
        except OSError:
            if link.sock is not None:
                link.sock.close()
            link.sock = None
            write({'id': message.get('id'), 'offline': True, 'error': "Nocturne isn't running."})


if __name__ == '__main__':
    main()
