#!/bin/bash
# Links Gmail to the automatic CCTV check. The password stays on the Pi only.
echo "=== HAL 9000: alert email setup ==="
echo
while true; do
  read -r -p "1) Your Gmail address (e.g. name@gmail.com): " U
  U="${U// /}"
  [[ "$U" == *@*.* ]] && break
  echo "   -> That does not look like an email address (missing the @). Enter the ADDRESS, the password comes next."
done
read -r -p "2) Where to receive alerts [press ENTER to use $U]: " T
T="${T// /}"; [ -z "$T" ] && T="$U"
while true; do
  read -r -s -p "3) Now paste the APP PASSWORD (16 letters, not shown while you paste) and press ENTER: " P; echo
  P="${P// /}"
  [[ "$P" =~ ^[A-Za-z]{16}$ ]] && break
  echo "   -> It must be 16 letters (spaces excluded). Try again."
done
umask 077
printf 'MAIL_USER=%s\nMAIL_PASS=%s\nMAIL_TO=%s\n' "$U" "$P" "$T" > "$HOME/.cctv-mail"
chmod 600 "$HOME/.cctv-mail"
echo "Sending test email to $T ..."
if python3 "$HOME/cctv-ai/watchdog.py" --test; then
  echo "OK! Check the inbox of $T (also look in Spam)."
else
  rm -f "$HOME/.cctv-mail"
  echo "Sending FAILED: re-check the address and app password, then re-run this command."
fi
