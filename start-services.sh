#!/data/data/com.termux/files/usr/bin/sh
# Auto-arranque/recuperación de servicios en ~/.termux/boot/start-services.sh.
# Es idempotente: lo llama Termux:Boot al arrancar y también el respaldo de
# termux-job-scheduler, que puede repetirlo cada 15 minutos.
export PATH="/data/data/com.termux/files/usr/bin:$PATH"

termux-wake-lock

if ! pgrep -x sshd >/dev/null 2>&1; then
    sshd
fi

if ! pm2 describe hermes >/dev/null 2>&1; then
    pm2 resurrect
fi

printf '%s servicios comprobados\n' "$(date '+%Y-%m-%d %H:%M:%S')" \
    >> "$HOME/.termux/boot/start-services.log"
