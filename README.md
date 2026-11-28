# GSM2SIP Telegram Bridge

A self-hosted bridge that forwards cellular SMS from a [GSM2SIP Android gateway](https://github.com/doer-ee/gsm2sip) to one authorized Telegram private chat. Use Telegram's **Reply** action on the exact forwarded message to send an SMS via its sender and SIM. An unquoted message is not sent.

```text
Android with GSM2SIP ⇄ Asterisk (SIP MESSAGE / AMI) ⇄ this bridge ⇄ Telegram
```

- Inbound messages are written to a local SQLite queue before Telegram delivery. Multiline SMS and Unicode are preserved.
- Pixel send and delivery events update the original outgoing message's reaction. A receipt arriving early is held for matching, not put in the inbox. A 👍 at submission is **not** a carrier delivery confirmation.
- The configured Telegram user and private chat must both match. The database contains SMS bodies and recipient details and should stay on the host.

## Requirements

A Linux host with systemd, Python 3.7+ (standard library only), SQLite 3.24+, timezone data, and Asterisk with PJSIP messaging, AMI, AGI, and `BASE64_ENCODE`. Start with an authenticated GSM2SIP endpoint that already works for SMS and emits `X-SMS-*` headers. The deployment this code was adapted from used Asterisk 18; this repo does not set up an Android phone, PBX, or Telegram account for you.

## Set up

1. Create your Telegram bot, open its private chat and send `/start`. Set the bot token and your numeric private chat ID in the local config. Use a dedicated bot; another polling process using the same token can interfere with the bridge.
2. Create the loopback-only AMI user from [manager.conf.example](examples/manager.conf.example) with a unique secret. Use your PBX's supported custom includes; managed FreePBX files may be regenerated. Do not expose AMI port 5038 to the internet.
3. Add [extensions.conf.example](examples/extensions.conf.example) via your custom dialplan include. On the authenticated phone endpoint, set `message_context=gsm2sip-sms`. Do not assign that context to anonymous trunks. The endpoint name used for outbound AMI must match `SMS_PJSIP_ENDPOINT` in the service; adjust it if your endpoint isn't named `gsm2sip`. The included service assumes the PBX runtime group is named `asterisk`.
4. On the PBX host, install the files. These are new-install commands; for an update, back up the existing files, then update the scripts and unit selectively. Never overwrite a populated config.

```sh
sudo install -d -m 0755 /usr/local/libexec/sms-telegram
sudo install -m 0755 src/sms_telegram.py /usr/local/libexec/sms-telegram/
sudo install -m 0755 src/sms-telegram-in.agi /var/lib/asterisk/agi-bin/
sudo install -d -m 0700 /etc/sms-telegram /var/lib/sms-telegram
sudo install -m 0600 examples/bridge.conf.example /etc/sms-telegram/bridge.conf
sudoedit /etc/sms-telegram/bridge.conf
sudo install -m 0644 examples/sms-telegram.service /etc/systemd/system/
```

   If needed, use `sudo systemctl edit sms-telegram` to set `Environment=SMS_PJSIP_ENDPOINT=your-endpoint`, `Environment=SMS_AMI_USER=your-ami-user`, or `Environment=SMS_TIMEZONE=America/Chicago` under `[Service]`. The default timezone is UTC.

5. Reload the affected PBX configs using your PBX's normal workflow. Confirm the AGI directory and these features (adjust the contexts if renamed), then start the bridge:

```sh
sudo asterisk -rx 'core show function BASE64_ENCODE'
sudo asterisk -rx 'dialplan show gsm2sip-sms'
sudo asterisk -rx 'manager show command MessageSend'
sudo systemctl daemon-reload
sudo systemctl enable --now sms-telegram
sudo systemctl status --no-pager sms-telegram
```

6. Send yourself a multiline test SMS. Check its displayed SIM, timestamps and line breaks. Quote that exact forwarded message when testing a reply. A carrier may not issue delivery confirmation, especially for some short codes.

## Tests and operations

Run `./tests/run.sh` on a development machine. It uses synthetic numbers and messages, an isolated SQLite database, and fake network calls. It does not send SMS or access Telegram. It covers AGI framing and Unicode, early and duplicate receipts, failed or late delivery events, and genuine incoming SMS containing JSON.

Store the bot token and AMI secret outside the repository. Back up the state database securely using SQLite's online backup or snapshot the entire database consistently with WAL; don't upload it or its journal. Pending inbox deliveries can replay after a restart; a submitted Telegram reply with the same message ID is not dispatched again automatically. A crash between recording a reply and submitting it can leave it unsent, so check the result before manually retrying. Release and setup instructions do not retroactively change old Telegram messages.

## License

[MIT](LICENSE)
