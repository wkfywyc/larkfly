"""Tiny 302 -> 200 server for examples/redirect.larkfly (start from project root)."""
import socket

s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", 18095))
s.listen(8)
while True:
    c, _ = s.accept()
    q = c.recv(4096)
    if q.startswith(b"GET /start "):
        c.sendall(b"HTTP/1.0 302 Found\r\nLocation: /final\r\n"
                  b"Content-Length: 0\r\nConnection: close\r\n\r\n")
    else:
        c.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 7\r\n"
                  b"Connection: close\r\n\r\nARRIVED")
    c.close()
