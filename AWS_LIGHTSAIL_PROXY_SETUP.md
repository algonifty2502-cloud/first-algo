# AWS Lightsail: Angel One maate Static IP Proxy Setup

Angel One SmartAPI live orders fakt **SmartAPI ma register karela static IP** thi j svikaare che.
Aa guide thi tame potanu nanu AWS server (VPS) banavsho, jeno IP kaymi rahe che. Pachhi website na
Angel One orders aa server na IP thi jashe.

```
Website → Backend → Tamaru AWS Lightsail server (static IP) → Angel One SmartAPI
```

- **Samay:** aashare 15–20 minute
- **Kharch:** aashare $7 / mahino (1 GB plan), GST alag. Static IP server sathe jodayelo hoy tyare free che.
- **Tamara computer ma kai install nathi karvanu.** Badhu browser ma thay che, Windows par pan.

> Aa guide ma `<STATIC_IP>` ane `<PROXY_PASSWORD>` jeva shabdo **tamari potani vigat** maate che.
> Tamaro IP ke password koi ne share na karo.

---

## Pagaluṁ 1: AWS account ane Lightsail

1. AWS account na hoy to banavo: https://portal.aws.amazon.com/billing/signup
   (Card ane mobile number thi verification thashe.)
2. Lightsail console kholo: https://lightsail.aws.amazon.com/ls/webapp/home/instances

---

## Pagaluṁ 2: Instance (server) banavo

1. Aa link sidhi **Mumbai** region ma instance banavvanu page khole che:
   https://lightsail.aws.amazon.com/ls/webapp/create/instance?region=ap-south-1
2. **Instance location:** `Mumbai, Zone A (ap-south-1a)` hovu joie.
3. **Select a platform:** **Linux operating system** pasand karo. (*"Linux apps" nahi*)
4. **Select a blueprint:** **Ubuntu 24.04 LTS**
5. **Choose your instance plan:**
   - Plan type: **General purpose**
   - Network type: **Dual-stack** (*"IPv6-only" nahi*)
   - Size: **$7 USD per month** (1 GB RAM). $5 (512 MB) pan chale, pan $7 vadhare bharosapatra che.
6. **Instance name:** jem ke `nifty-proxy`
7. **Automatic snapshots:** band j rakho.
8. **Create instance** dabavo. 1–2 minute ma state **Running** thashe.

> "Plans in Mumbai include lower data transfer allowances" sandesh dekhay to chinta nathi: proxy
> mahine thoda MB j vapre che.

---

## Pagaluṁ 3: Static IP, port ane IPv6

Instance par click karo → **Networking** tab kholo.

1. **Static IP:** **Attach static IP / Create static IP** → location Mumbai → instance `nifty-proxy`
   pasand karo → naam aapo → **Create**.
   Je IP dekhay te **tamaro `<STATIC_IP>`** che. Lakhi rakho.
2. **IPv4 Firewall** → **+ Add rule** → Application **Custom**, Protocol **TCP**, Port **8888** → **Create**.
   (SSH 22 no rule pehla thi che, tene rehva do.)
3. **IPv6 networking** → IPv6 **disable** karo.
   *Jaruri che: nahi to Angel One ne IPv6 dekhai shake ane order AG7002 bhool thi fail thay.*
4. Upar **System status check** ane **Instance status check** banne **Passed** thay tyare aagal vadho.

---

## Pagaluṁ 4: Proxy (tinyproxy) install karo

Instance na page par **Connect** tab → **Connect using SSH** dabavo. Browser ma kaali terminal khulshe.
Niche ni commands copy kari ne terminal ma paste karo (**Paste into terminal** button pan vaprai shake) ane Enter dabavo.

**4.1 Install** (koi prashna aave to Enter dabavo):
```bash
sudo apt update && sudo apt -y upgrade && sudo apt -y install tinyproxy ufw
```

**4.2 Tamaro proxy password banavo:**
```bash
openssl rand -hex 16
```
Je 32 akshar dekhay te **tamaro `<PROXY_PASSWORD>`** che. Lakhi rakho. Username `algouser` raheshe.

**4.3 Proxy setting.** Pehli line ma `PASTE_PASSWORD_HERE` ni jagyae tamaro password mukī ne aakhu ek saathe paste karo:
```bash
PROXY_PASS='PASTE_PASSWORD_HERE'
sudo cp /etc/tinyproxy/tinyproxy.conf /etc/tinyproxy/tinyproxy.conf.backup
sudo sed -i -E 's/^Allow /#Allow /' /etc/tinyproxy/tinyproxy.conf
sudo sed -i -E 's/^#?DisableViaHeader.*/DisableViaHeader Yes/' /etc/tinyproxy/tinyproxy.conf
sudo sed -i -E 's/^Port .*/Port 8888/' /etc/tinyproxy/tinyproxy.conf
printf '\n# --- Angel One static IP proxy ---\nBasicAuth algouser %s\nFilter "/etc/tinyproxy/filter"\nFilterDefaultDeny Yes\n' "$PROXY_PASS" | sudo tee -a /etc/tinyproxy/tinyproxy.conf > /dev/null
printf '%s\n' '^apiconnect\.angelone\.in$' '^api\.ipify\.org$' | sudo tee /etc/tinyproxy/filter > /dev/null
sudo systemctl restart tinyproxy && sudo systemctl enable tinyproxy && systemctl status tinyproxy --no-pager | head -5
```
Chhelli line ma **`active (running)`** dekhavu joie.

**4.4 Server firewall:**
```bash
sudo ufw allow 22/tcp && sudo ufw allow 8888/tcp && sudo ufw --force enable && sudo ufw status
```

Aa setting thi:
- username/password vagar koi proxy vapri nahi shake;
- proxy fakt Angel One SmartAPI (ane IP tapas) maate j kaam karshe, biji website maate nahi.

---

## Pagaluṁ 5: Tamara computer parthi tapas

Windows ma **PowerShell** kholo (Start → "PowerShell"). `<PROXY_PASSWORD>` ane `<STATIC_IP>` ni jagyae tamari vigat mukī ne chalavo:
```powershell
curl.exe -x http://algouser:<PROXY_PASSWORD>@<STATIC_IP>:8888 https://api.ipify.org
```
Jawab ma **tamaro static IP** aavvo joie. Aave to proxy taiyar che.

Vaikalpik: biji website block che te tapasva (aa **fail** thavu joie):
```powershell
curl.exe -x http://algouser:<PROXY_PASSWORD>@<STATIC_IP>:8888 https://example.com
```

---

## Pagaluṁ 6: SmartAPI ma IP register karo

1. https://smartapi.angelbroking.com/ par login karo → **My Profile → My APIs**.
2. Je app ni **API Key website ma vaparo cho**, teni **Primary Static IP** ma tamaro `<STATIC_IP>` nakhi ne save karo.
3. Dhyan: Angel One IP **athvadiya ma ek j vaar** badalva de che.

---

## Pagaluṁ 7: Website par Angel One proxy sathe connect karo

1. Website → **Multi-Broker** → Angel One pehla thi connected hoy to **Disconnect**, pachhi **Connect**.
2. API Key, Client Code, PIN ane TOTP bharo. Niche **Static IP Proxy** vibhag ma:
   - **Proxy IP:** `<STATIC_IP>`
   - **Proxy Port:** `8888`
   - **Proxy Username:** `algouser`
   - **Proxy Password:** `<PROXY_PASSWORD>`
3. **Test Proxy** dabavo → lilo sandesh *"Proxy working. Angel One will see IP …"* aavvo joie, ane te IP SmartAPI vala IP sathe sarkho hovo joie.
4. **Authenticate & Save** dabavo. Angel One card par **"Static IP Proxy: …:8888"** dekhashe.

Have tamara Angel One orders, funds ane positions tamara static IP thi jashe. Live mode chalu karta pehla ek nanu test order mukī ne tapasjo ke AG7002 bhool nathi aavti.

---

## Dhyan rakhvani vaato

- Server **Running** ane static IP **jodayelo** rahe tya sudhi IP badlato nathi.
- Instance **Delete** karta pehla static IP alag (detach) na karo. Kyay jodayelo na hoy evo static IP chaarj kare che.
- Proxy band hoy ke password khoto hoy to order **bija IP thi nathi jato**; website par chokhi bhool dekhashe.
- Password badalvo hoy: Pagaluṁ 4.2 thi navo banavo, `/etc/tinyproxy/tinyproxy.conf` ma `BasicAuth` vadi line badlo
  (ke 4.3 fari chalavo), `sudo systemctl restart tinyproxy`, ane website par navā password sathe fari connect karo.

**Kaam ni commands (server terminal ma):**

| Kaam | Command |
|---|---|
| Proxy chalu che? | `systemctl status tinyproxy --no-pager` |
| Proxy restart | `sudo systemctl restart tinyproxy` |
| Proxy log | `sudo tail -n 50 /var/log/tinyproxy/tinyproxy.log` |
| Server no public IP | `curl -4 https://api.ipify.org` |
