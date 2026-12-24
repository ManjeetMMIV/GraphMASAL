# Deploy COMPASS on Oracle Cloud Always Free

This guide runs COMPASS on a free Oracle Cloud ARM server. The server is always on, with no sleep and no cold starts, and has 12–24 GB of RAM. It costs $0: Oracle asks for a card only to verify your identity and never charges an Always Free account.

Your data stays where it is:

- **Neo4j Aura** holds the knowledge graph.
- **MongoDB Atlas** holds users, chats and course files.

Only generated audio and slides live on the server, in Docker volumes that survive restarts.

What runs on the server:

```
browser ──HTTPS──> Caddy (ports 80/443, automatic Let's Encrypt certificate)
                     └──> COMPASS app (uvicorn, port 8000, ONNX models baked into the image)
                              ├──> Neo4j Aura
                              ├──> MongoDB Atlas
                              └──> OpenAI API
```

This uses the `deploy-oracle` branch. Render keeps using `deploy`, and `main` is not touched.

---

## 1. Create the Oracle Cloud account

1. Sign up at <https://signup.cloud.oracle.com> and choose the free account.
2. **Home region:** pick it carefully, because you cannot change it later and free ARM servers exist only in your home region. Choose the region nearest your Aura and Atlas databases: **Singapore** if they are in Singapore, otherwise **Mumbai** or **Hyderabad**.
3. Wait for the "account is ready" email. It can take a few minutes.

## 2. Create the server

Go to the menu (☰), then **Compute → Instances → Create instance**.

| Setting | Value |
|---|---|
| Name | `compass` |
| Image | **Canonical Ubuntu 24.04** (click *Change image*) |
| Shape | *Change shape* → **Ampere** → `VM.Standard.A1.Flex`, **2 OCPU, 12 GB** (up to 4 OCPU / 24 GB is still free) |
| Networking | Create a new VCN and public subnet, with **Assign a public IPv4 address** on |
| SSH keys | **Generate a key pair for me**, then **download the private key** (keep it safe) |
| Boot volume | Default (about 47 GB) is fine. Up to 200 GB in total is free |

Click **Create**. When it shows **Running**, copy the **Public IP address**.

> **"Out of capacity for shape VM.Standard.A1.Flex"?** This is common in India regions. Try another *Availability domain* if there is one, use 1 OCPU / 6 GB, or retry later. Nothing is billed for failed attempts.

## 3. Open ports 80 and 443 in Oracle's firewall

On the instance page, click the **subnet**, then the **Default Security List**, then **Add Ingress Rules**. Add two rules:

| Source CIDR | IP protocol | Destination port |
|---|---|---|
| `0.0.0.0/0` | TCP | `80` |
| `0.0.0.0/0` | TCP | `443` |

The server's own firewall (iptables) also blocks these ports. `setup.sh` opens them in step 7.

## 4. Get a free domain name (needed for HTTPS)

**Option A, recommended:** DuckDNS gives you a fixed, readable name.

1. Go to <https://www.duckdns.org> and sign in with GitHub or Google.
2. Create a subdomain, for example `compass-demo`.
3. Put the server's public IP in **current ip** and click **update ip**.
4. Your domain is `compass-demo.duckdns.org`.

**Option B, nothing to sign up for:** skip this step. `setup.sh` will use `<ip-with-dashes>.sslip.io`, for example `140-238-1-2.sslip.io`.

## 5. Let the server reach MongoDB Atlas

In Atlas, go to **Network Access → Add IP Address** and enter the server's public IP. Neo4j Aura needs no allowlist.

## 6. Log in and copy the code and `.env`

From your Windows computer, in PowerShell, using the key you downloaded:

```powershell
# Let only you read the key, or ssh refuses it
icacls "C:\path\to\ssh-key.key" /inheritance:r /grant:r "$($env:USERNAME):(R)"

# Copy your local .env (new Aura creds, Atlas, OpenAI, LangSmith) to the server
scp -i "C:\path\to\ssh-key.key" "D:\ML Projects\imggencheck\GraphMASAL\.env" ubuntu@<PUBLIC_IP>:~/compass.env

# Log in
ssh -i "C:\path\to\ssh-key.key" ubuntu@<PUBLIC_IP>
```

Then, on the server:

```bash
sudo apt-get update && sudo apt-get install -y git
git clone -b deploy-oracle https://github.com/ManjeetMMIV/GraphMASAL.git ~/GraphMASAL
mv ~/compass.env ~/GraphMASAL/.env
chmod 600 ~/GraphMASAL/.env
```

If the GitHub repo is private, create a read-only fine-grained token (GitHub → Settings → Developer settings → Fine-grained tokens → this repo only → *Contents: Read-only*). Clone with `https://<TOKEN>@github.com/ManjeetMMIV/GraphMASAL.git`.

## 7. Run the setup script

```bash
cd ~/GraphMASAL
bash deploy/oracle/setup.sh compass-demo.duckdns.org    # or: bash deploy/oracle/setup.sh   (sslip.io)
```

The script:

1. Checks `.env`.
2. Opens ports 80 and 443 in iptables, and keeps the rules after a reboot.
3. Adds 2 GB of swap.
4. Installs Docker.
5. Builds the image and starts the app and Caddy.

The first build takes about 5–15 minutes. Open `https://compass-demo.duckdns.org` about a minute after it finishes.

## 8. Check that it works

```bash
sudo docker compose -f deploy/oracle/docker-compose.yml ps            # both "running", app "healthy"
sudo docker compose -f deploy/oracle/docker-compose.yml logs app | grep -E "\[models\]|\[startup\]"
curl -I https://compass-demo.duckdns.org/                             # HTTP/2 200
sudo docker stats --no-stream                                         # memory use per container
```

In the browser, check these:

- Log in.
- Upload a student PDF.
- Chat: words should stream in, not arrive all at once.
- Generate audio and slides.
- Run `sudo docker compose -f deploy/oracle/docker-compose.yml restart app` and check that the audio and slides are still there.

The teacher material `RAG_Notes_MMIV.pdf` failed on Render with *Knowledge graph unavailable*. Delete it in the teacher console and upload it again.

## Day-to-day

```bash
cd ~/GraphMASAL
# Update to the latest deploy-oracle commit
git pull && sudo docker compose -f deploy/oracle/docker-compose.yml up -d --build
# Follow logs
sudo docker compose -f deploy/oracle/docker-compose.yml logs -f app
# Roll back to an earlier commit
git checkout <commit> && sudo docker compose -f deploy/oracle/docker-compose.yml up -d --build
# Stop everything (the volumes, media and certificates are kept)
sudo docker compose -f deploy/oracle/docker-compose.yml down
```

The containers restart by themselves after a crash or a server reboot (`restart: unless-stopped`).

## Things to know

- **Idle reclaim:** Oracle may stop an Always Free server that stays almost completely idle for 7 days. Use it now and then before the demo, or start it again from the console if it gets stopped.
- **Changed `.env`:** run `sudo docker compose -f deploy/oracle/docker-compose.yml up -d` to apply the change. No rebuild is needed.
- **Public IP:** it stays the same while the server exists. If you ever recreate the server, update DuckDNS and the Atlas allowlist.
