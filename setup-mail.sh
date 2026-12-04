#!/bin/bash
# Collega Gmail al controllo automatico della CCTV. La password resta solo sul Pi.
echo "=== HAL 9000: configurazione email di avviso ==="
echo
while true; do
  read -r -p "1) Il tuo indirizzo Gmail (es. nome@gmail.com): " U
  U="${U// /}"
  [[ "$U" == *@*.* ]] && break
  echo "   -> Non sembra un indirizzo email (manca la @). Scrivi l'INDIRIZZO, la password viene dopo."
done
read -r -p "2) Dove ricevere gli avvisi [premi INVIO per usare $U]: " T
T="${T// /}"; [ -z "$T" ] && T="$U"
while true; do
  read -r -s -p "3) Ora incolla la PASSWORD PER LE APP (16 lettere, non si vede mentre incolli) e premi INVIO: " P; echo
  P="${P// /}"
  [[ "$P" =~ ^[A-Za-z]{16}$ ]] && break
  echo "   -> Deve essere di 16 lettere (spazi esclusi). Riprova."
done
umask 077
printf 'MAIL_USER=%s\nMAIL_PASS=%s\nMAIL_TO=%s\n' "$U" "$P" "$T" > "$HOME/.cctv-mail"
chmod 600 "$HOME/.cctv-mail"
echo "Invio email di prova a $T ..."
if python3 "$HOME/cctv-ai/watchdog.py" --test; then
  echo "OK! Controlla la posta di $T (guarda anche nello Spam)."
else
  rm -f "$HOME/.cctv-mail"
  echo "Invio NON riuscito: ricontrolla indirizzo e password per le app, poi rilancia questo comando."
fi
