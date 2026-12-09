# Codec Renamer

Web-dashboard dat videobestanden op je NAS scant met `ffprobe`, de echte video- en audiocodecs detecteert en de bestandsnamen daarop aanpast, bv.
`9.2009.1080p.BluRay.x264.YIFY.mkv` → `9.2009.1080p.BluRay.H265.EAC3.mkv`.

Eerst zie je alleen een voorbeeld (dry run); er wordt pas iets hernoemd als je op **Alles hernoemen** klikt.

## Gebruik

1. Open het dashboard. Je ziet de mappen onder `/media` als lijst met vinkjes. Er wordt niets automatisch gescand.
2. **Mappen kiezen:** typ in het filterveld, klik op een beginletter (A, B, ..., 0-9, #), en gebruik **Selecteer zichtbare** om alles wat getoond wordt aan te vinken. Met het pijltje (`›`) open je een map om dieper te kijken.
3. Klik op **Scan selectie**, of **Scan alles in deze map**. De scan draait op de server met een voortgangsbalk en resterende tijd; de resultaten verschijnen terwijl hij loopt. Je kunt de pagina sluiten en later terugkomen, de scan loopt door en de resultaten staan er weer. Met **Annuleren** stop je hem.
4. Standaard zie je alleen films die hernoemd moeten worden (zet "alleen te hernoemen" uit voor alles) en kun je zoeken in de resultaten. Controleer de voorstellen, vink eventueel films aan en klik op **Alles hernoemen**. Zonder selectie worden alle getoonde, wijzigbare films hernoemd, na een bevestiging.

Voor grote bibliotheken (duizenden films): de scan probeert `WORKERS` (standaard 4) films tegelijk en onthoudt het resultaat per bestand (grootte + wijzigingsdatum) in een cache. Een volgende scan slaat alles over wat niet veranderd is en is dan in seconden klaar. Koppel `/data` aan een map op je NAS voor een cache die ook na het bijwerken van de container blijft bestaan:

```yaml
    volumes:
      - /volume1/media/movies:/media
      - /volume1/docker/codec-renamer:/data   # cache; moet schrijfbaar zijn voor de container-gebruiker
```

Zonder die koppeling werkt alles ook; de cache gaat dan verloren als de container opnieuw wordt gemaakt. Synology-systeemmappen (`@eaDir`, `#recycle`, `#snapshot`) en verborgen mappen worden altijd overgeslagen.

## Beveiliging: login + 2FA

De app vraagt een gebruikersnaam, wachtwoord en een 6-cijferige code uit Google Authenticator (of Microsoft Authenticator, Aegis, 2FAS, ...). Zonder `AUTH_PASSWORD` start de app **niet bruikbaar** (je ziet een melding), zodat je hem niet per ongeluk open op internet zet.

Zet in je compose-bestand:

```yaml
    environment:
      - AUTH_USER=admin                       # standaard "admin"
      - AUTH_PASSWORD=kies-een-lang-wachtwoord
```

**Eerste keer:** open de site en log in met gebruikersnaam en wachtwoord. Omdat 2FA nog niet is gekoppeld, krijg je daarna een QR-code. Scan die met je authenticator-app, vul de code in, klaar. Doe dit meteen na het starten (wie als eerste met het wachtwoord inlogt koppelt zijn eigen app). De koppeling wordt bewaard in `/data` (`totp.secret`); daarom is `/data` aan een map koppelen aan te raden. Lukt dat niet, dan toont de app na het koppelen een regel `TOTP_SECRET=...` die je in je compose kunt zetten.

**Opnieuw koppelen** (telefoon kwijt): verwijder `totp.secret` uit de `/data`-map (of haal `TOTP_SECRET` uit je compose) en herstart. Bij de volgende login stel je 2FA opnieuw in.

Verder:

- Een gebruikte code werkt maar één keer. Na 5 foute pogingen wordt een IP-adres 15 minuten geblokkeerd (en na 30 foute pogingen in totaal iedereen).
- Sessies duren 12 uur (`SESSION_HOURS`). Het cookie is `HttpOnly`, `SameSite=Lax` en `Secure` zodra de verbinding https is.
- Liever een hash dan een leesbaar wachtwoord in je compose? `docker exec -it codec-renamer python app.py hash-password`, en zet de uitkomst als `AUTH_PASSWORD_HASH` (vervang elke `$` door `$$` in een compose-bestand).
- Een eigen 2FA-code genereren zonder QR-pagina: `docker exec -it codec-renamer python app.py new-totp`.
- Alleen op een vertrouwd netwerk zonder login: zet `AUTH_DISABLED=1`.

### Achter Nginx Proxy Manager

1. Maak een **Proxy Host** voor je domein. Forward Hostname/IP is het IP van je NAS, Forward Port `7885` (of de containernaam en poort `8000` als NPM en deze container in hetzelfde Docker-netwerk zitten). Scheme: `http`.
2. Tabblad **SSL**: vraag een Let's Encrypt-certificaat aan en zet **Force SSL** aan.
3. NPM stuurt `X-Forwarded-For` en `X-Forwarded-Proto` standaard mee; de app gebruikt die voor het echte IP-adres (blokkering) en het `Secure`-cookie (`TRUST_PROXY=1`, standaard aan). Zet `TRUST_PROXY=0` als je de app zonder proxy aan internet hangt.
4. Zet de poort `7885` niet open op je router; alleen NPM hoeft erbij. Eventueel kun je in NPM extra een Access List toevoegen.
5. `/healthz` is zonder login bereikbaar (voor Docker en monitoring) en geeft alleen `ok`.

## Wat er in de naam wordt aangepast

Alles wordt uit de echte video gelezen (`ffprobe`), niet uit de bestaande naam:

- **Resolutie** (`2160p`, `1080p`, `720p`, `576p`, `480p`) uit de beeldafmetingen. Ontbreekt ze in de naam, dan wordt ze toegevoegd; klopt ze niet (naam zegt `1080p`, bestand is 720p), dan wordt ze gecorrigeerd. Bij 2160p laat `4K`/`UHD` in de naam staan.
- **Videocodec** (`H264`, `H265`, `AV1`, ...): een oude tag (`x264`, `HEVC`, ...) wordt vervangen, een ontbrekende wordt toegevoegd (na de bron, anders na de resolutie).
- **Audiocodec**: een bestaande tag (`AC3`, `DD5.1`, `AAC`, ...) wordt vervangen. Een ontbrekende wordt niet toegevoegd.
- **Jaar**: alleen toegevoegd als het in de mapnaam staat (`Titanic (1997)/Titanic.mkv`) en nog niet in de bestandsnaam zit.
- **Opmaak:** de titel houdt zijn spaties, vanaf jaar/resolutie/bron/codec worden de delen met punten verbonden (`12 Years a Slave.2013.1080p.H265`). Haakjes om het jaar verdwijnen.
- Bron (`BluRay`, `WEB-DL`, ...) en releasegroep (`-RARBG`) staan niet in het bestand en blijven zoals ze in de naam staan.

Voorbeelden:

```
Titanic (1997)/Titanic.mkv                  ->  Titanic.1997.1080p.H265.mkv
12 Years a Slave 2013 1080p H265.mkv        ->  12 Years a Slave.2013.1080p.H265.mkv
Heat.1995.BluRay.x264-RARBG.mkv (1280x536)  ->  Heat.1995.720p.BluRay.H264-RARBG.mkv
Film.1080p.x265.mkv (echt 720p, h264)       ->  Film.720p.H264.mkv
```

## Inhoud van de repo

```
├── app.py               # Flask-dashboard (web UI op poort 8000)
├── codec-renamer.py     # Optionele CLI-versie (dry run + --apply)
├── Dockerfile
├── .github/workflows/docker.yml   # bouwt het image naar ghcr.io
├── docker-compose.yml
└── requirements.txt
```

## Draaien op een Synology NAS

1. Pas in `docker-compose.yml` het pad `/volume1/media/movies` aan naar je filmbibliotheek.
2. Zet de map op de NAS (bv. `/volume1/docker/codec-renamer`) en start via SSH:
   ```bash
   cd /volume1/docker/codec-renamer
   sudo docker compose up -d --build
   ```
   Of gebruik **Container Manager → Project → Aanmaken** en wijs naar deze map.
3. Open `http://<nas-ip>:8000`.

Update na een wijziging: `sudo docker compose pull && sudo docker compose up -d` (image van GitHub Actions) of `sudo docker compose up -d --build` (lokaal bouwen).

### Image via GitHub Actions

Bij elke push naar `main` bouwt `.github/workflows/docker.yml` het image en zet het op `ghcr.io/bigbuud/codec-renamer:latest`. Zet het package na de eerste run op **public** (GitHub → Packages → package settings), anders moet je op de NAS eerst `docker login ghcr.io` doen.

## Let op

- De mediamap wordt **schrijfbaar** gemount; de container hernoemt echt bestanden.
- Er is **geen login**. Zet poort 8000 niet open naar internet; gebruik het alleen in je LAN.
- Bijbehorende bestanden met dezelfde naam worden **mee hernoemd**: `.srt`, `.ass`, `.ssa`, `.sub`, `.idx`, `.vtt`, `.sup`, `.smi` en `.nfo`, ook met taal- of forced-deel (`Film.nl.srt`, `Film.en.forced.srt`). Je ziet ze in het dashboard onder de bestandsnaam. Bestaat een nieuwe naam al, dan wordt die film overgeslagen en als fout gemeld. Lukt een hernoeming halverwege niet, dan wordt alles voor die film teruggedraaid. Bestanden als `poster.jpg` blijven ongemoeid.
- Draait de container als root, dan blijven de rechten van de bestanden gelijk (hernoemen wijzigt geen eigenaar).

## CLI (zonder Docker)

```bash
python codec-renamer.py /pad/naar/films            # dry run
python codec-renamer.py /pad/naar/films --apply    # echt hernoemen
python codec-renamer.py . --recursive --apply
```
Vereist `ffmpeg`/`ffprobe` en Python 3.8+.
