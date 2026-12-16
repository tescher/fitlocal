# FitLocal

A personal workout trainer that runs on your home network. The app and data live on your desktop computer; access it from any device (tablet, laptop, phone) in your home via a web browser.

## Setup

### 1. Install Dependencies

```bash
pip install -r requirements.txt
```

### 2. Set Your Anthropic API Key

Create a `.env` file in the `fitlocal/` directory (copy from the example):

```bash
cp .env.example .env
```

Edit `.env` and add your key:

```
ANTHROPIC_API_KEY=sk-ant-your-key-here
```

### 3. Run the App

```bash
python app.py
```

The database is created automatically on first run. The server starts on port 5000 and binds to all network interfaces.

### 4. Access from Your Desktop

Open a browser and go to:

```
http://localhost:5000
```

### 5. Access from Another Device on Your Network

First, find your desktop's local IP address:

**Windows:**
```
ipconfig
```
Look for "IPv4 Address" under your active network adapter (usually something like `192.168.1.x` or `192.168.0.x`).

**Linux/Mac:**
```
ip addr
# or
ifconfig
```
Look for the `inet` address on your active interface (e.g., `eth0`, `wlan0`, `en0`).

Then on your other device (tablet, laptop, phone), open a browser and go to:

```
http://<your-desktop-ip>:5000
```

For example: `http://192.168.1.100:5000`

### 6. Firewall

Your desktop's firewall must allow inbound connections on port 5000.

**Windows:**
```
netsh advfirewall firewall add rule name="FitLocal" dir=in action=allow protocol=TCP localport=5000
```

**Linux (ufw):**
```
sudo ufw allow 5000/tcp
```

### 7. Tip: Use a Static IP

To keep the bookmark stable on your workout room device, assign a static local IP to your desktop in your router's settings (often called "DHCP Reservation" or "Static Lease").

### 8. Optional: Voice with the Trainer Chat

The trainer chat on the workout page has two checkboxes: **Voice input** (talk instead of type) and **Speak replies** (the trainer's answers are read aloud).

- **Speak replies** works in any modern browser. On Linux, Google Chrome has the best-sounding voices; Firefox needs the `speech-dispatcher` package and sounds robotic.
- **Voice input** needs **Google Chrome** (or Edge/Safari). Firefox can't turn speech into text, and Ubuntu's Chromium Snap package lacks Google's speech service. Chrome sends the audio to Google to transcribe it.

Browsers only allow the microphone on HTTPS or `localhost` pages. FitLocal on your network is plain `http://`, so on the workout room machine, tell Chrome to treat it as secure (one time):

1. In Chrome, open `chrome://flags/#unsafely-treat-insecure-origin-as-secure`
2. Set it to **Enabled** and enter your FitLocal address, e.g. `http://192.168.1.100:5000`
3. Click **Relaunch**
4. The first time you tap the 🎤 button, allow microphone access when Chrome asks

To install Chrome on 64-bit Ubuntu/Debian:

```
wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt install ./google-chrome-stable_current_amd64.deb
```

Tap 🎤, speak, and pause: your message sends when you stop talking (tap 🎤 again to send early). The checkboxes are remembered per device.

**On an iPad (or iPhone):** use **Safari** with the **https** address (e.g. your Opalstack site). Every iPad browser runs on Safari's engine, only Safari offers speech-to-text to web pages, and there is no way to allow the microphone on a plain `http://` page. If the mic reports that speech recognition is off, turn on **Dictation** in Settings > General > Keyboard. Spoken replies and the check-in chime start working after your first tap on the page (iPad Safari only plays sound that a tap started), and nothing plays while the iPad is in silent mode.

---

### 9. Optional: Let the Coach Email You

In the trainer chat you can ask "Send me a message about ..." and the coach emails it to your account's
own address (one email per message, at most 10 a day; check-ins never send mail).

On a server with a `sendmail` program (Opalstack has one at `/usr/local/bin/sendmail`) this works with no
setup: mail goes out from the server's default sender (`tescher@opal20.opalstack.com` on Opalstack).
Set `SENDMAIL_PATH=off` to turn that off. To use an SMTP server instead (needed on Windows), add these to
`.env` and restart; they take priority over sendmail:

```
SMTP_HOST=smtp.us.opalstack.com
SMTP_PORT=587            # 587 = STARTTLS, 465 = SSL
SMTP_USER=your_mailbox   # Opalstack: the mailbox name, not the address
SMTP_PASSWORD=mailbox_password
MAIL_FROM=FitLocal Coach <coach@your-domain.com>
```

On Opalstack, create a mailbox under **Email → Add Mailbox** (its first password is in the dashboard's
notice log). `MAIL_FROM` must be an address on a domain you've added to the Opalstack dashboard. Opalstack
allows 750 messages a day for the whole account. With neither SMTP nor sendmail, the coach says email isn't set up.

## User Accounts & Registration

FitLocal uses an email whitelist to control who can register. Registration is closed unless a user's email appears in `instance/whitelist.txt`.

### Inviting a user

Add their email to the whitelist (one email per line):

```bash
echo "friend@example.com" >> instance/whitelist.txt
```

They can then go to `/register` and create an account with any password they choose. Once registered, their account works permanently — you can remove them from the whitelist and it has no effect (the list is only checked at registration time, not login).

### Closing registration

Delete or empty the file:

```bash
> instance/whitelist.txt   # empties the file
# or
rm instance/whitelist.txt  # removes it entirely
```

Either way, no new registrations will be accepted until an email is added again.

### Example `whitelist.txt`

```
you@example.com
spouse@example.com
trainer@example.com
```

### Docker note

`instance/whitelist.txt` lives in the mounted volume alongside `fitlocal.db`, so it persists across container rebuilds and is never baked into the image.

---

## Run on Startup

### Windows (Task Scheduler)

**Step 1: Create a wrapper batch script**

Task Scheduler won't load your `.env` file automatically, so create a file called `run_fitlocal.bat` in the `fitlocal/` folder with this content:

```bat
@echo off
set ANTHROPIC_API_KEY=sk-ant-your-key-here
cd /d C:\Users\tim\claude-code\ai_trainer\fitlocal
python app.py
```

Replace `sk-ant-your-key-here` with your actual API key.

**Step 2: Create the scheduled task**

1. Open Task Scheduler (`Win+R` → `taskschd.msc`)
2. Click **"Create Basic Task"**
3. Name it `FitLocal`
4. Trigger: **"When the computer starts"**
5. Action: **"Start a program"**
   - Program: `C:\Users\tim\claude-code\ai_trainer\fitlocal\run_fitlocal.bat`
   - Start in: `C:\Users\tim\claude-code\ai_trainer\fitlocal`
6. Click Finish
7. Right-click the task → **Properties** → check **"Run whether user is logged on or not"**

Alternatively, you can skip the batch script by setting `ANTHROPIC_API_KEY` as a permanent system environment variable (Control Panel → System → Advanced System Settings → Environment Variables), then point Task Scheduler directly at `python` with argument `app.py`.

### Linux (systemd)

Create `/etc/systemd/system/fitlocal.service`:

```ini
[Unit]
Description=FitLocal Workout Trainer
After=network.target

[Service]
Type=simple
User=your-username
WorkingDirectory=/path/to/fitlocal
ExecStart=/usr/bin/python3 app.py
Restart=on-failure
Environment=ANTHROPIC_API_KEY=your-key-here

[Install]
WantedBy=multi-user.target
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable fitlocal
sudo systemctl start fitlocal
```
