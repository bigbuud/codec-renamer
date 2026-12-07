# Codec Renamer

Web-dashboard dat videobestanden op je NAS scant met `ffprobe`, de echte video- en audiocodecs detecteert en de bestandsnamen daarop aanpast, bv.
`9.2009.1080p.BluRay.x264.YIFY.mkv` → `9.2009.1080p.BluRay.H265.EAC3.mkv`.

Eerst zie je alleen een voorbeeld (dry run); er wordt pas iets hernoemd als je op **Alles hernoemen** klikt.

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
