# DigitalOcean VPS: Angel One maate Static IP Proxy Setup

Aa guide dar user maate che. Potanu VPS banavo, ema proxy chalu karo, ane website par connect karo.
Tamaru backend Railway par j rahe che. Fakt Angel One ni requests tamara VPS na static IP thi jashe.

```
Website (Vercel) → Backend (Railway) → Tamaru VPS (static IP) → Angel One SmartAPI
```

Kul samay: aashare 15 minute. Kharch: aashare ₹450–650 / mahine (Droplet + GST).

---

## Bhaag 1: Droplet (VPS) banavo

1. **digitalocean.com** par account banavo ane card umero.
2. Upar jamni baju **Create → Droplets** par click karo.
3. **Choose Region:** **Bangalore** (BLR1).
4. **Choose an image:** **Ubuntu 24.04 (LTS) x64**.
5. **Choose Size:**
   - **Droplet Type:** Basic
   - **CPU options:** Regular
   - Plan: **$6/mo (1 GB RAM, 1 vCPU, 25 GB SSD)**. $4/mo vado plan pan chale, pan 1 GB vadhare bharosapatra che.
6. **Choose Authentication Method:** **Password**. Ek majboot root password raakho (16+ akshar) ane surakshit jagyae lakhi rakho.
7. **Advanced options:** **IPv6 chalu NA karo** (box khalij rakho). Angel One IPv4 address j register kare che.
8. **Hostname:** `nifty-proxy` (ke tamari pasand nu naam).
9. Backups ni jarur nathi. **Create Droplet** dabavo.
10. Droplet bani jay pachhi list ma eno **ipv4** address dekhashe, jem ke `139.59.10.20`.
    **Aa j tamaro static IP che.** Ene lakhi rakho.

> **Reserved IP ni jarur nathi.** Droplet chalu rahe, restart thay ke power off/on thay, to pan eno ipv4
> address e j rahe che. Te fakt Droplet **Destroy** (delete) karo tyare j jaay che. DigitalOcean ma
> bahar jati requests Droplet na potana ipv4 thi j jaay che, Reserved IP thi nahi. Etle SmartAPI ma
> Droplet no ipv4 j register karvo.

---

## Bhaag 2: Proxy (tinyproxy) install karo

1. Droplet ni list ma tamara Droplet par click karo, pachhi **Access → Launch Droplet Console** kholo.
   Browser ma ek kaali screen (terminal) khulshe. Tya `root` tarike login thashe.

2. System update ane proxy install. Aa command copy kari ne console ma paste karo ane Enter dabavo:

   ```bash
   apt update && apt -y upgrade && apt -y install tinyproxy ufw
   ```

   Koi purple screen ma prashna aave to fakt Enter dabavo.

3. Proxy no password banavo. Aa command ek random password banavi ne batavshe:

   ```bash
   openssl rand -hex 16
   ```

   Je 32 akshar dekhay te **Proxy Password** che. Lakhi rakho.
   **Proxy Username** tarike `algouser` vaparishu.

4. Proxy setting. Niche ni command ma `PASTE_PASSWORD_HERE` ni jagyae upar no password mukî ne
   aakhi command ek saathe paste karo:

   ```bash
   PROXY_PASS='PASTE_PASSWORD_HERE'
   cp /etc/tinyproxy/tinyproxy.conf /etc/tinyproxy/tinyproxy.conf.backup
   sed -i -E 's/^Allow /#Allow /' /etc/tinyproxy/tinyproxy.conf
   sed -i -E 's/^#?DisableViaHeader.*/DisableViaHeader Yes/' /etc/tinyproxy/tinyproxy.conf
   sed -i -E 's/^Port .*/Port 8888/' /etc/tinyproxy/tinyproxy.conf
   printf '\n# --- Angel One static IP proxy ---\nBasicAuth algouser %s\nFilter "/etc/tinyproxy/filter"\nFilterDefaultDeny Yes\n' "$PROXY_PASS" >> /etc/tinyproxy/tinyproxy.conf
   printf '%s\n' '^apiconnect\.angelone\.in$' '^api\.ipify\.org$' > /etc/tinyproxy/filter
   systemctl restart tinyproxy && systemctl enable tinyproxy && systemctl status tinyproxy --no-pager | head -5
   ```

   Chhelli line ma **active (running)** dekhavu joie.

   Aa setting nu mahatva:
   - **BasicAuth:** username/password vagar koi aa proxy vapri nahi shake.
   - **Filter:** proxy fakt Angel One SmartAPI (`apiconnect.angelone.in`) ane IP check
     (`api.ipify.org`) maate j kaam karshe. Biji koi website maate nahi.

5. Firewall chalu karo. Fakt SSH (22) ane proxy (8888) port khula rahe:

   ```bash
   ufw allow 22/tcp && ufw allow 8888/tcp && ufw --force enable && ufw status
   ```

---

## Bhaag 3: Proxy tapaso (laptop parthi)

Laptop ma PowerShell kholo. `DROPLET_IP` ane `PASSWORD` ni jagyae tamari vigat mukî ne chalavo:

```powershell
curl.exe -x http://algouser:PASSWORD@DROPLET_IP:8888 https://api.ipify.org
```

Jawab ma **tamara Droplet no ipv4** aavvo joie. Aavo hoy to proxy barabar che.

Biji website block che ke nahi te tapasva (aa **fail** thavu joie, 403 / Filtered):

```powershell
curl.exe -x http://algouser:PASSWORD@DROPLET_IP:8888 https://example.com
```

---

## Bhaag 4: SmartAPI ma IP register karo

1. **smartapi.angelbroking.com** par login karo, pachhi **My Profile → My APIs**.
2. Je app nu API Key tame website ma vaparo cho, te app na **Primary Static IP** ma Droplet no ipv4 mukî ne save karo.
3. Yaad rakho: Angel One IP **athvadiya ma ek j vaar** badalva de che.

---

## Bhaag 5: Website par connect karo

1. Website ma **Multi-Broker** page kholo.
2. Angel One pehla thi connected hoy to **Disconnect** dabavo.
3. **Connect Angel** dabavo. Pop-up ma API Key, Client Code, PIN ane TOTP pehla ni jem bharo.
4. Niche **Static IP Proxy (optional)** vibhag ma bharo:
   - **Proxy IP (VPS Static IP):** Droplet no ipv4, jem ke `139.59.10.20`
   - **Proxy Port:** `8888`
   - **Proxy Username:** `algouser`
   - **Proxy Password:** Bhaag 2 no password
5. **Test Proxy** dabavo. Lilo sandesh aavvo joie: *Proxy working. Angel One will see IP …*
   - Aa IP ane SmartAPI ma register karelo IP **sarkha** hova joie.
6. **Authenticate & Save** dabavo.
7. Angel One card par **Static IP Proxy: 139.59.10.20:8888** dekhashe. Have tamara badha Angel One
   orders, funds, positions ane login aa IP thi jashe.

Proxy na bharo (khali rakho) to pehla ni jem sidhu connection thashe. Laptop par `localhost` thi chalavo
tyare aa saru che.

---

## Suraksha ane bharoso

- Requests **HTTPS** ma jaay che. Proxy vacche thi password, token ke order ni vigat vanchi shakto nathi.
- Proxy no password website na database ma **encrypted** rahe che.
- Proxy band hoy ke password khoto hoy, to order **sidha Railway na IP thi nahi jaay**. Teni jagyae
  chokhi bhool dekhashe. Pachhi Droplet chalu che ke nahi te tapaso.
- Order (place/modify/cancel) kyarey bijī vaar aapmeḷe nathi mokalato. Jawab na male to backend
  Angel One ni order book ma tapase che.
- Speed: backend proxy sathe nu connection khulu rakhe che (keep-alive), etle dar request ma fakt
  ek network round-trip laage che.

## Kaam ni commands (Droplet Console ma)

| Kaam | Command |
|---|---|
| Proxy chalu che? | `systemctl status tinyproxy --no-pager` |
| Proxy restart | `systemctl restart tinyproxy` |
| Proxy log | `tail -n 50 /var/log/tinyproxy/tinyproxy.log` |
| Password badalvo | `/etc/tinyproxy/tinyproxy.conf` ma `BasicAuth` vadi line badlo, pachhi restart. Website par pan navo password nakhi ne re-connect karo. |
| Droplet nu IP | `curl -4 https://api.ipify.org` |

**Dhyan:** Droplet **Destroy** karsho to IP jato rahe che. Power off/on ke reboot thi IP nathi badlato.
