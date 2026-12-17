#!/usr/bin/env bash
# Run from the operator's laptop. Only the program travels as an argument.
# The Google app password is read privately on kristina-prod, after sudo.
set -euo pipefail
program=$(python3 -I -c 'import sys, shlex; print(shlex.quote(sys.stdin.read()))' <<'PY'
import getpass
import os
import re
import smtplib
import ssl
import subprocess
import sys
import warnings
from pathlib import Path

sender = "aiagent2046@gmail.com"
service = "kristina-lava-webhook.service"
env = Path("/etc/kristina-activation.env")
drop = Path("/etc/systemd/system") / (service + ".d") / "90-activation-mail.conf"
if not sys.stdin.isatty() or os.geteuid() != 0:
    sys.exit("Interactive sudo session required.")
warnings.simplefilter("error", getpass.GetPassWarning)
subprocess.run(["systemctl", "cat", service], stdout=subprocess.DEVNULL, check=True)
if any(p.exists() or p.is_symlink() for p in (env, drop)):
    sys.exit("Existing SMTP configuration detected. No files changed.")
password = "".join(getpass.getpass(f"Google app password for {sender} (hidden): ").split())
if not re.fullmatch("[a-zA-Z0-9]{16}", password):
    sys.exit("Expected a 16-character Google app password. No files changed.")

for port in (465, 587):
    try:
        ctx = ssl.create_default_context()
        if port == 465:
            client = smtplib.SMTP_SSL("smtp.gmail.com", port, timeout=15, context=ctx)
        else:
            client = smtplib.SMTP("smtp.gmail.com", port, timeout=15)
        with client:
            if port == 587:
                client.starttls(context=ctx)
            client.login(sender, password)
            if client.noop()[0] != 250:
                sys.exit("SMTP NOOP failed. No files changed.")
        break
    except smtplib.SMTPAuthenticationError as exc:
        sys.exit(f"Gmail rejected authentication ({exc.smtp_code}). No files changed.")
    except OSError as exc:
        print(f"SMTP port {port}: {type(exc).__name__}")
else:
    sys.exit("Gmail SMTP unavailable. No files changed.")

settings = (
    "ACTIVATION_SMTP_HOST=smtp.gmail.com\n"
    f"ACTIVATION_SMTP_PORT={port}\n"
    f"ACTIVATION_SMTP_FROM={sender}\n"
    f"ACTIVATION_SMTP_USER={sender}\n"
    f"ACTIVATION_SMTP_PASSWORD={password}\n"
)
drop.parent.mkdir(mode=0o755, exist_ok=True)
created = []
try:
    for path, content in ((env, settings), (drop, f"[Service]\nEnvironmentFile={env}\n")):
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        created.append(path)
        with os.fdopen(fd, "w") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    files = subprocess.check_output(
        ["systemctl", "show", service, "-p", "EnvironmentFiles", "--value"], text=True
    )
    if str(env) not in files:
        sys.exit("systemd did not load the mail configuration.")
except BaseException:
    for path in reversed(created):
        path.unlink(missing_ok=True)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    raise
print(f"SMTP OK ({port}) | systemd OK | no email sent | restart pending")
PY
)
ssh -t kristina-prod "sudo /usr/bin/python3 -I -c $program" </dev/tty
