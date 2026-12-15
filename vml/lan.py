"""Talking to things on the local network, for LanRequest, LanScan and Crypt (see the engine's commands of those
names). Nothing here knows what any device is: that is for an app's own Lua (a driver) to know. Bytes cross to Lua
as hex, so that nothing is lost on the way; headers as lines, "Name: value"."""
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import socket
import ssl
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

LIMIT = 2 * 1024 * 1024


def local(host):
    """Whether host is an address on a home network (or this machine): the only ones LanRequest will ask."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.version == 4 and (ip.is_private or ip.is_link_local or ip.is_loopback)


def request(method, url, headers="", body=""):
    """One web request to a device on the local network: (status, body as hex, headers as lines, what went wrong).
    Redirects aren't followed; https is taken on trust (a device's certificate is its own)."""
    try:
        u = urllib.parse.urlsplit(str(url))
        if u.scheme not in ("http", "https") or not u.hostname:
            return "", "", "", "Only http:// and https:// addresses can be asked."
        if not local(u.hostname):
            return "", "", "", "LanRequest only asks devices on the local network, by their number (192.168.1.60)."
        data = bytes.fromhex(str(body)) if body else None
        sent = {}
        for line in str(headers or "").splitlines():
            name, colon, value = line.partition(":")
            if colon and name.strip():
                sent[name.strip()] = value.strip()
        if u.scheme == "https":
            context = ssl.create_default_context()
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            c = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=8, context=context)
        else:
            c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=8)
        try:
            c.request(str(method or "GET").upper(), (u.path or "/") + ("?" + u.query if u.query else ""), body=data, headers=sent)
            r = c.getresponse()
            got = r.read(LIMIT + 1)
            if len(got) > LIMIT:
                return str(r.status), "", "", "The answer was over 2 MB."
            lines = "\n".join(f"{k.lower()}: {v}" for k, v in r.getheaders())
            return str(r.status), got.hex(), lines, ""
        finally:
            c.close()
    except ValueError:
        return "", "", "", "The body isn't hex."
    except (socket.timeout, ConnectionError, OSError):
        return "", "", "", "It couldn't be reached."
    except Exception as exc:
        return "", "", "", str(exc) or "It couldn't be reached."


def networks():
    """The start of each local network this machine is on: ["192.168.1.", ...]."""
    bases = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))                       # (nothing is sent: it only finds which address would be used)
        bases.append(s.getsockname()[0].rsplit(".", 1)[0] + ".")
        s.close()
    except OSError:
        pass
    return bases


def scan(ports, bases=None):
    """What on the local network has one of these ports open: JSON [{"host": "192.168.1.60", "port": 80}, ...]."""
    wanted = [int(p) for p in str(ports).replace(" ", "").split(",") if p.isdigit() and 0 < int(p) < 65536][:8]
    bases = networks() if bases is None else bases
    if not wanted:
        return "", "Which ports: 80 or 80,8080..."
    if not bases:
        return "", "This machine isn't on a network."

    def look(where):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.7)
        try:
            s.connect(where)
            return {"host": where[0], "port": where[1]}
        except OSError:
            return None
        finally:
            s.close()

    with ThreadPoolExecutor(96) as pool:
        found = [f for f in pool.map(look, [(base + str(i), p) for base in bases for i in range(1, 255) for p in wanted]) if f]
    return json.dumps(found), ""


def crypt(what, a="", b="", c=""):
    """The arithmetic a device's protocol asks for, hex in and hex out; "" if it can't be done.
    sha1 / sha256 / md5 (data); hmac-sha256 (key, data); aes-cbc-encrypt / aes-cbc-decrypt (key, iv, data: padded
    as PKCS7); random (how many bytes)."""
    try:
        what = str(what).lower()
        if what in ("sha1", "sha256", "md5"):
            return hashlib.new(what, bytes.fromhex(a)).hexdigest()
        if what == "hmac-sha256":
            return hmac.new(bytes.fromhex(a), bytes.fromhex(b), hashlib.sha256).hexdigest()
        if what == "random":
            return os.urandom(max(1, min(1024, int(a)))).hex()
        if what in ("aes-cbc-encrypt", "aes-cbc-decrypt"):
            from cryptography.hazmat.primitives import padding
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            cipher = Cipher(algorithms.AES(bytes.fromhex(a)), modes.CBC(bytes.fromhex(b)))
            if what.endswith("encrypt"):
                pad = padding.PKCS7(128).padder()
                e = cipher.encryptor()
                return (e.update(pad.update(bytes.fromhex(c)) + pad.finalize()) + e.finalize()).hex()
            d = cipher.decryptor()
            unpad = padding.PKCS7(128).unpadder()
            return (unpad.update(d.update(bytes.fromhex(c)) + d.finalize()) + unpad.finalize()).hex()
    except Exception:
        pass
    return ""
