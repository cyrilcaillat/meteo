# meteo

Page météo d'une station Weather Underground (PWS), dans le style de la page `fullscreen` de Wunderground.

- `meteo.py` : terminal par défaut, `--html FILE` pour écrire la page, `--serve` pour un petit serveur HTTP local (`/?station=ID&units=m|e`).
- `meteo.conf` : station par défaut, unités, port, durée du cache, dossier des copies.
- `deploy/meteo.service` : unité systemd (`/etc/systemd/system/`).
- `deploy/index.php` : relais PHP pour Apache (utilise la copie disque si le service est arrêté).

Les mesures viennent de la station Wunderground (la clé API publique est extraite à l'exécution de la page). Les prévisions à 16 jours, les conditions actuelles, la tendance de pression et la pluie sur 24 h viennent d'[Open-Meteo](https://open-meteo.com) (gratuit, sans clé, usage non commercial) ; la phase de lune est calculée localement.

Installation : `meteo.py` et `meteo.conf` dans `/opt/meteo`, puis `systemctl enable --now meteo`.
