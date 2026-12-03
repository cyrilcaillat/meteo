# meteo

Page météo d'une station Weather Underground (PWS), dans le style de la page `fullscreen` de Wunderground.

- `meteo.py` : terminal par défaut, `--html FILE` pour écrire la page, `--serve` pour un petit serveur HTTP local (`/?station=ID&units=m|e`).
- `meteo.conf` : station par défaut, unités, port, durée du cache, dossier des copies.
- `deploy/meteo.service` : unité systemd (`/etc/systemd/system/`).
- `deploy/index.php` : relais PHP pour Apache (utilise la copie disque si le service est arrêté).

La clé API publique est extraite à l'exécution de la page Wunderground.

Installation : `meteo.py` et `meteo.conf` dans `/opt/meteo`, puis `systemctl enable --now meteo`.
