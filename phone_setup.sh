#!/data/data/com.termux/files/usr/bin/bash
# تسطيب البوت على الموبايل (Termux). بيسألك عن المفاتيح وبعدين يسطّب كل حاجة.
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"

echo ""
echo "===== هسألك عن 4 حاجات (الصق كل واحدة ودوس Enter) ====="
if [ ! -f "$SRC/.env" ]; then
  read -r -p "1) توكن البوت من BotFather: " TG
  read -r -p "2) رقمك على تيليجرام (اللي البوت قالهولك بـ /id): " UID_
  read -r -p "3) مفتاح Gemini: " GEM
  read -r -p "4) مفتاح Groq (لو مش معاك دوس Enter): " GRQ
  cat > "$SRC/.env" <<EOF
TELEGRAM_BOT_TOKEN=$TG
ALLOWED_USER_IDS=$UID_
GEMINI_API_KEY=$GEM
GEMINI_MODEL=gemini-3.5-flash-lite
GROQ_API_KEY=$GRQ
GROQ_MODEL=openai/gpt-oss-120b
TIMEZONE=Africa/Cairo
HISTORY_LIMIT=20
EOF
  echo "✅ المفاتيح اتحفظت"
fi

echo "==> 1/3 تحديث Termux..."
yes | pkg update >/dev/null 2>&1 || true
pkg install -y proot-distro procps

echo "==> 2/3 تسطيب Ubuntu (5-10 دقايق أول مرة)..."
ROOTFS="$PREFIX/var/lib/proot-distro/installed-rootfs/ubuntu"
[ -d "$ROOTFS/usr" ] || proot-distro install ubuntu
[ -d "$ROOTFS/usr" ] || { echo "❌ Ubuntu متسطبش، شغّل الأمر تاني"; exit 1; }

echo "==> 3/3 تسطيب مكتبات البوت (5-10 دقايق)..."
mkdir -p "$ROOTFS/root/bot"
cp -r "$SRC"/. "$ROOTFS/root/bot/"
proot-distro login ubuntu -- bash -c "
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y && apt-get install -y python3 python3-venv python3-pip
  cd /root/bot && { [ -d venv ] || python3 -m venv venv; }
  ./venv/bin/pip install -q --upgrade pip && ./venv/bin/pip install -r requirements.txt
"

cat > "$HOME/start-bot.sh" <<'EOS'
#!/data/data/com.termux/files/usr/bin/bash
termux-wake-lock 2>/dev/null || true
if pgrep -f "python bot.py" >/dev/null; then echo "✅ البوت شغال بالفعل"; exit 0; fi
echo "🤖 البوت بيشتغل... سيب Termux مفتوح في الخلفية"
proot-distro login ubuntu -- bash -c 'cd /root/bot && while true; do ./venv/bin/python bot.py; echo "هيتشغل تاني بعد 10 ثواني"; sleep 10; done'
EOS
chmod +x "$HOME/start-bot.sh"
grep -q "start-bot.sh" "$HOME/.bashrc" 2>/dev/null || echo '[ -z "$BOT_STARTED" ] && export BOT_STARTED=1 && ~/start-bot.sh' >> "$HOME/.bashrc"
mkdir -p "$HOME/.termux/boot" && cp "$HOME/start-bot.sh" "$HOME/.termux/boot/"

echo ""
echo "✅ خلصنا!"
exec "$HOME/start-bot.sh"
