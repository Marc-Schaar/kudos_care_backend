# Project: Kudos Care — Backend (Django & DRF)

## Was ist Kudos Care?

Eine Wartungs-Tracking-App für Fahrräder/Motorräder, **mit oder ohne Strava**. Nutzer melden
sich per E-Mail-Link, Passwort oder Strava-OAuth an. Fahrten kommen aus dem Radcomputer der
App, als GPX/FIT/TCX-Datei, von Hand oder — bei verbundenem Strava — von dort; selbst
erfasste Fahrten lädt die App auf Wunsch zu Strava hoch, ohne dass sie beim Zurückmelden
doppelt entstehen. Fahrten ("Rides") und Bikes werden gespeichert,
historische Wetter-/Winddaten werden pro Ride ergänzt (Open-Meteo), und der Verschleiß von
Bike-Komponenten (Kette, Reifen, Bremsbeläge, ...) wird anhand von km/Stunden/Tagen seit
Montage getrackt, zusätzlich wetter-gewichtet (Regen/Hitze/Kälte/Wind pro Ride, siehe
`app_maintenance/api/services.py::WeatherWearService`), mit Status `ok` / `warn` / `critical`.
Eine optionale KI-Erklärung (Gemini/Groq) narriert auf Anfrage die berechneten Zahlen in
Worten, berechnet aber nie selbst. Bei Wartungsbedarf (aktuell oder anhand einer
Fahrt-Vorhersage) sowie bei Erstanmeldung verschickt die App automatisch E-Mails (Brevo SMTP,
siehe `app_notifications`). Quellsprache und viele Code-Kommentare
sind Deutsch, dazu Englisch und Italienisch (siehe „Sprachen und Einheiten“).
Zugehöriges Frontend: `kudos_care_frontend` (Angular), siehe dessen `CLAUDE.md`.

## Tech Stack

- Python 3.11+, Django 6.0, Django REST Framework 3.17
- **PostgreSQL + PostGIS** (django.contrib.gis) — kein SQLite-Fallback trotz generischer
  Annahme, Ride-Tracks sind `LineStringField`/`PointField`
- Celery 5.6 + Redis (Broker & Result-Backend) für asynchrone Jobs (Strava-Sync, Webhook-Import)
- Session-Cookie-Auth (kein JWT, kein `djangorestframework-simplejwt`)
- Datei-Import: `fitdecode` (FIT), `defusedxml` (GPX/TCX — Nutzerdateien nie mit dem
  normalen XML-Parser lesen), `timezonefinder` (Zeitzone am Startpunkt, ~33 MB Daten,
  wird erst beim ersten Import geladen)
- Windows-Dev: `core/settings.py` hardcodet einen QGIS-Pfad für GDAL/GEOS — nur lokal relevant

## Commands

- Install: `pip install -r requirements.txt`
- Migrations: `python manage.py makemigrations && python manage.py migrate`
- Dev Server: `python manage.py runserver`
- Celery Worker (nötig für Strava-Sync/Webhook): `celery -A core worker -l info` (Redis muss laufen)
- Celery Beat (nötig für die täglichen `app_notifications`-Checks): `celery -A core beat -l info`
  — zusätzlich zum Worker; in Produktion als eigenes Supervisor-Programm `celery-beat`
  eingerichtet, wird von `deploy.yml` mitneugestartet
- Tests: `python manage.py test` (kein pytest konfiguriert, trotz anderslautender Vermutung)
- Texte: `python tools/i18n/texts.py` (neue Texte in `locale/texts.json` eintragen, Sprachdateien bauen)
- Mails ansehen: `python manage.py preview_emails --language en --units us`
- Linter/Formatter: **`PYTHONUTF8=1 isort . && black . && flake8`** (isort vor black —
  black glättet danach, was isort umbricht). Alle drei stehen in `requirements.txt`;
  Konfiguration in `pyproject.toml` (black + isort mit `profile = "black"`) und `.flake8`
  (`max-line-length = 88`, `E203`/`W503`/`E501` aus, weil sie black direkt
  widersprechen). **`PYTHONUTF8=1` ist unter Windows nicht optional:** ohne den
  UTF-8-Modus liest isort mit der ANSI-Codepage und überspringt jede Datei, die `→` oder
  `≈` enthält, *stillschweigend* — gemessen 8 Dateien, darunter `app_maintenance/models.py`
  und `api/views.py`. Der Lauf meldet trotzdem Erfolg.

## Sprachen und Einheiten

- **Texte:** Deutsch steht im Code, Englisch und Italienisch in `locale/texts.json`. Ablauf und
  Stolperfallen in `tools/i18n/README.md`. Kein Text an den Nutzer ohne `_()`.
- **Sprache einer Anfrage** kommt aus `Accept-Language` (setzt das Frontend), ohne oder mit einer
  fremden Sprache gilt Deutsch. `LocaleMiddleware` stellt um, aber nicht zurück: Tests, die den
  Header schicken, räumen mit `translation.deactivate` auf.
- **Sprache im Konto:** `Profile.language` und `Profile.units` (`metric`/`uk`/`us`), das Gerät meldet
  beides per `PATCH me/`. Sie gelten für alles ohne Anfrage: Mails aus Celery laufen in
  `with reader(profile):`.
- **Maße** (`core/region.py`): gerechnet, gespeichert und mit der App gesprochen wird nur metrisch.
  Umgerechnet wird erst im fertigen Satz, also in Mails und KI-Texten (`distance()`, `speed()`,
  `temperature()`, `weekday_and_date()`, …).
- **Katalognamen** bleiben in der Datenbank deutsch, an ihnen hängen Migrationen, Prompts und
  Namensregeln. Gezeigt wird `label`/`display_name`/`display_label` (`app_maintenance/catalog.py`).
  Schickt die App den übersetzten Namen unverändert zurück, verhindert `stored_name()`, dass er so
  gespeichert wird. Vorlagen mit `owner` werden nie übersetzt.
- **KI-Texte:** der Prompt nennt `answer_language()`. Jeder gespeicherte Text hat ein Feld `*_for`
  (`written_for()`, z.B. `en-us`) und gilt nur für diese Sprache und diese Einheiten.
- **Gespeicherte Fehler** (`sync_error`, `StravaUpload.error`) liegen deutsch in der Datenbank und
  werden beim Ausgeben übersetzt.

## Architektur — Apps

- **`app_auth`** — Konten und Anmeldung. **`Profile`** (1:1 am Django-`User`, bis Migration
  `0011` hieß es `StravaProfile`): Einwilligungen, Mail-Flags, `verified_email`,
  `auto_upload_to_strava`; Bikes und Fahrten hängen daran (FK-Name `athlete`, historisch).
  **`StravaConnection`** (optional, 1:1 am Profil, `related_name="strava"`): `athlete_id`
  (eindeutig), Tokens, `scope`, Sync-Status. `profile.strava_connection` liefert sie oder
  `None`. **Views finden das Profil über `request.user`** (`app_auth/profiles.py::
  profile_for()`), nicht mehr über `session["strava_athlete_id"]` — den Session-Key gibt es
  nicht mehr. Strava-pflichtige Endpoints antworten ohne Verbindung mit 403
  `strava_not_connected` (`strava_connection_for()`).
  **Anmelden ohne Strava** (`app_auth/account.py`, Endpoints unter `/api/auth/`):
  `email-link/` ist Registrierung und Magic Link zugleich — bestätigtes Konto → Login-Link,
  sonst ein Link, der das Konto anlegt; die Antwort ist in beiden Fällen gleich (keine
  Adress-Enumeration). `email-link/confirm/` löst ein, `login/` meldet per Passwort an,
  `password/` setzt/ändert es, `verify-email/` schickt den Bestätigungslink erneut.
  **Die Registrierung nimmt bewusst kein Passwort** (Pre-Account-Hijacking: sonst belegt
  jemand eine fremde Adresse mit seinem Passwort); in den 15 Minuten nach einer Anmeldung
  per Link darf ein Passwort ohne das alte gesetzt werden — das ist zugleich „Passwort
  vergessen". Tokens sind signiert (`django.core.signing`), nicht gespeichert, aber
  einmalig: sie tragen `last_login` und `verified_email`, die die erste Anmeldung ändert.
  Login-Links gelten 15 min, Konto-Links 3 Tage. **`Profile.verified_email`** ist die
  eindeutige, kleingeschriebene Login-Adresse, getrennt von `User.email` (Benachrichtigungen):
  eine unbestätigte Adresse öffnet nie ein Konto; `PATCH me/` mit neuer Adresse schickt den
  Bestätigungslink. Konto-Mails gehen synchron raus (`EMAIL_TIMEOUT`), unabhängig vom
  Opt-out; die Links zeigen auf `FRONTEND_URL/app/login/link`. Drosselung: DRF
  `ScopedRateThrottle` (`auth_login`, `auth_email`) plus höchstens 3 Links je Adresse in
  15 min (`PER_ADDRESS_LIMIT`, still verworfen).
  **Code neben dem Link** (`app_auth/login_code.py`): der Link öffnet sich im Standardbrowser,
  nicht dort, wo jemand gerade eine Fahrt speichern will (Bluefy, Store-App, anderes Gerät).
  `email-link/` antwortet deshalb mit einer `request`-Id, die Mail trägt sechs Ziffern,
  `email-code/ {request, code}` meldet genau dieses Fenster an. Gespeichert ist nur der HMAC
  (`LoginCode`), 15 min, 5 Versuche je Anfrage, 6 Codes je Konto und Stunde. Die Zähler
  stehen in der Datenbank: der Default-Cache ist je Prozess ein eigener. Link und Code
  verbrauchen sich gegenseitig (`account_state()`).
  **Strava** (`app_auth/strava_oauth.py`): `POST /api/strava/auth/` meldet mit Strava an
  (legt bei Bedarf Konto + Verbindung an), `POST /api/strava/connect/` hängt Strava an das
  eingeloggte Konto. Ein Strava-Konto, das schon einem anderen Kudos-Konto gehört → 409
  `strava_account_in_use`, ein zweites für dasselbe Konto → 409
  `strava_already_connected`; zusammengeführt wird nie. Beim Verbinden wird ein von Hand
  angelegtes Rad gleichen Namens mit dem Strava-Rad verknüpft statt verdoppelt
  (`api/utils.py::sync_bikes_from_strava`, auch im vollen Sync).
  `GET|PATCH|DELETE /api/strava/me/`, `POST /api/strava/logout/` bleiben. `GET me/` liefert
  `athlete_id` (`null` ohne Strava), `strava_connected`, `email`, `login_email`,
  `email_verified`, `has_password`, `auto_upload_to_strava`, `email_notifications_enabled`,
  `rider_weight_kg` (Aero-Auswertung, freiwillig, `null` löscht),
  `needs_email`, die Einwilligungen, `ask_for_weather` und `can_upload`/`private_routes`; `PATCH me/`
  (`UserSettingsSerializer`) schreibt `email` an den Django-`User`, alles andere ans
  `Profile`. Wird zum ersten Mal eine Adresse gesetzt und `welcome_email_sent_at`
  ist noch leer, wird die bei der Erstanmeldung ins Leere gelaufene Willkommens-Mail
  nachgeholt.
  `DELETE me/?confirm=true` löscht das Konto samt aller Daten (Art. 17 DSGVO): es reicht,
  den `User` zu löschen — `Profile` hängt per OneToOne-CASCADE daran, `StravaConnection`,
  `Bike`/`Ride` per CASCADE am Profil, alles Weitere daran (die Originaldateien der Fahrten
  per `post_delete`-Signal). Die Bestätigung im Query-String ist
  Pflicht, weil ein versehentliches DELETE jahrelange Fahrthistorie entfernt.
  **Die E-Mail-Adresse wird bewusst nicht gehasht** — sie existiert ausschließlich zum
  Versenden (`app_notifications/services.py::send_templated_email`), an einen Hash lässt
  sich nichts schicken, und für Adressen wäre er ohnehin in Minuten rückrechenbar.
  Stattdessen ist sie dort entfernt, wo sie ohne Zweck sichtbar wäre: **nicht im Admin**
  (`UserWithoutEmailAdmin` ersetzt Djangos `UserAdmin`; `ProfileAdmin` sucht nicht
  über `user__email` — eine Suche verriete die Adresse auch ohne Anzeige, weil ein
  Treffer sie bestätigt) und **nicht in Logs** (bei Versandfehlern steht die
  Profil-Id; Logdateien leben länger und werden breiter gelesen als die Datenbank).
  **Einwilligungen** (`app_auth/consent.py`): `Profile.weather_consent_at`,
  `route_weather_consent_at` und `ai_consent_at` sind Zeitpunkte statt Flags, weil sie der Nachweis sind; `GET|PATCH me/`
  bilden sie als Bools ab. Stravas API Agreement verbietet die Weitergabe von Nutzerdaten an
  Dritte ohne ausdrückliche Einwilligung. Ohne Wetter-Einwilligung gehen beim Import keine
  Koordinaten an Open-Meteo (`recompute_wind` überspringt solche Nutzer und holt nach einer
  späteren Zustimmung die alten Fahrten nach). Ohne KI-Einwilligung liefern die KI-Endpoints 403
  `ai_consent_required`; `wear-impact` gibt stattdessen die Zahlen mit
  `ai_consent_required: true`. **Die Prüfung gehört direkt vor den Anbieter-Aufruf**, Gecachtes
  bleibt lesbar. Neue KI-Endpoints brauchen dieselbe Prüfung, Tests die Einwilligung im Setup.
  **Nach dem Wetter fragt die Startseite** nach der ersten Fahrt (`app_auth/weather_prompt.py`,
  `ask_for_weather` in `me/`); „Nicht jetzt" ist `PATCH me/ {weather_prompt_declined: true}` und
  gilt 30 Tage, das zweite Nein und jeder Widerruf für immer. **Zustimmen holt das Wetter alter
  Fahrten nach** (`app_dashboard/api/weather_backfill.py`, Task `backfill_ride_weather`): in
  Häppchen, die sich selbst weiterreichen, je Konto eine Kette (`Profile.weather_backfill_at`),
  Einwilligung vor jeder Fahrt neu gelesen, Verschleiß erst am Ende neu gerechnet.
  `calibration_consent_at` ist die Ausnahme ohne Dritte: sie erlaubt, Prüfungen und Fahrten für
  die Kalibrierung aller auszuwerten (`app_maintenance/api/calibration.py`).
  **Keine KI auf Daten von Strava und Wahoo** (`PARTNER_SOURCES`, `app_dashboard/api/partner_policy.py`,
  dort auch Wahoos Regeln): Stravas API Policy
  (ab 1. Juni 2026, §5.3) verbietet Strava-Daten „directly or indirectly“ im Betrieb einer
  KI, ausdrücklich auch im Kontextfenster und für alles daraus Abgeleitete — eine
  Einwilligung ändert daran nichts. Strava-Daten = Fahrten mit `source=strava`; eine im
  Radcomputer aufgezeichnete und danach hochgeladene Fahrt zählt nicht dazu. Fahrt-
  Zusammenfassung → 403 `strava_data_no_ai`, `wear-impact` → Zahlen mit
  `strava_data: true`; Wetter-Erklärung, Prüfanleitung und Zustandsbericht prüfen, ob eine
  Strava-Fahrt in den Nutzungszeiträumen der Teile liegt (eine vor dem Einbau zählt nicht).
  **An Dritte geht davon nichts** (§2.3, §5.10), auch nicht mit Zustimmung oder auf
  „Teilen“: wer etwas öffentlich macht, fragt `OwnRides`.
  Beim Trennen verschwinden die Fahrten, ihre km stecken aber im Übertrag: darum setzt
  `ride_removal.py` `Component.has_partner_history`, und die Sperre bleibt.
  **Diese Prüfung steht vor dem Cache**, anders als die Einwilligung: ein gespeicherter
  Text dazu ist selbst abgeleitete Strava-Daten. Migration `app_maintenance/0033` hat die
  vorhandenen gelöscht. Neue KI-Endpoints brauchen diese Prüfung ebenso. Kudo (Rad-Assistent)
  bekommt nur Hersteller/Modell aus der Eingabe und den Radtyp, keine Strava-Daten.
  **Datenexport** (Art. 20): `GET /api/auth/export/` (`app_auth/export.py`), gestreamtes
  JSON mit Konto, Rädern, Teilen, Zeiträumen, Wartung, Radcomputer-Einstellungen, Orten
  (entschlüsselt) und allen Fahrten samt Strecke und Rohdaten. Zeilen entstehen generisch
  aus den Model-Feldern, was nie hinein darf, steht in `NEVER_EXPORTED` (Tokens, Passwort,
  Dateipfad, Geheimtext). Drosselung `data_export` (`THROTTLE_DATA_EXPORT`, 10/h).
  Offen: die GPS-Tracks in `Ride.track`/`RideStream.latlngs` sind ein deutlich
  sensiblerer Datensatz als jede Adresse.
  `api/utils.py` hat
  `get_valid_access_token()`/`strava_get()`/`strava_request()` als geteilten
  Strava-HTTP-Helper mit Token-Refresh + 401-Retry — von anderen Apps wiederverwendet. Sie
  nehmen eine `StravaConnection` oder ein Profil mit Verbindung (sonst
  `StravaNotConnected`).
  Tests legen Konten mit `app_auth/testing.py::make_profile()` an: Profil- und Strava-Felder
  gemischt, ohne `strava_athlete_id` entsteht ein Konto ohne Strava.
- **`app_dashboard`** — Ride-Ingestion, Geodaten, Wetter/Wind. Models `Ride` (PostGIS-Track,
  `weather_data` JSONField, FK zu `Profile`+`Bike`), `RideStream` (Rohdaten-Zeitreihe).
  **`api/wind.py` ist die einzige Quelle für alles Windbezogene** (ersetzt das frühere
  `api/utils.py`, das dabei entfallen ist). `build_wind_segments()` teilt den vollen
  GPS-Stream in Abschnitte *gleicher Distanz* und rechnet je Abschnitt den dortigen Kurs
  gegen den auf diesen Zeitpunkt interpolierten Wind (Richtung zirkulär interpoliert, sonst
  läge zwischen 350° und 10° die Südrichtung). Davon abgeleitet: `average_headwind()`
  (distanzgewichtet → die Kopfzeilen-Zahl) und `hourly_headwind()` (→ das Chart). Dadurch
  können Text, Chart und Karte nicht mehr auseinanderlaufen — vorher gab es drei
  unabhängige Berechnungen mit drei verschiedenen Ergebnissen. Ohne GPS-Stream greift
  `build_coarse_wind_segment()` (Start-Ziel-Gerade), erkennbar an `wind_source="coarse"`.
  Fehlen die Wetterdaten ganz, entstehen **reine Geometrie-Abschnitte**
  (`wind_source="none"`, `headwind=None`) und die Route wird neutral gezeichnet — die
  Einfärbung ist ein Overlay, kein Existenzgrund für die Strecke. Genau daran hing der
  Prod-Bug „Streckenverlauf: keine Daten": Bestandsfahrten lieferten vorher gar keine
  Abschnitte und die Karte blieb leer.
  Die Abschnitte werden **nicht persistiert**, sondern im Detail-Request aus `RideStream`
  + `weather_data` rekonstruiert (`hourly_from_weather_data()`); dafür liegt seit dem
  Refactoring `wind_direction_10m` mit in `weather_data`. **Altfahrten ohne dieses Feld
  bleiben auf `wind_source="none"` (Strecke sichtbar, keine Einfärbung), bis
  `recompute_wind` gelaufen ist — der Backfill gehört zu jedem Deploy dieser Änderung.**
  **Fahrten ohne Strava.** `Ride.source` (`RideSource`: `strava` | `recorder` | `file` |
  `manual` | `apple_health` | `health_connect` | `wahoo`, Model-Default bewusst `manual` — eine fälschlich als `strava` markierte Fahrt
  würde beim Trennen gelöscht), `Ride.strava_id` nullable (NULL = nicht auf Strava),
  `Ride.external_id` (UUID vom Client, eindeutig je Athlet — Idempotenzschlüssel und
  `external_id` beim Strava-Upload), `Ride.start_date_utc` (echte UTC für den Abgleich;
  NULL bei Altfahrten), `Ride.source_file` (die hochgeladene Datei, unverändert).
  `POST /api/activities/import/` (multipart: GPX/TCX/FIT aus dem Radcomputer oder vom
  Gerät), `POST /api/activities/manual/`, `PATCH /api/activities/<id>/` (Name, Rad, `indoor` — ein
  Radwechsel rechnet beide Räder neu; liegt die Fahrt auf Strava, siehe `push_ride_edit()`), `DELETE /api/activities/<id>/` (nur nicht von Strava
  stammende Fahrten; 400 `strava_ride` sonst, weil der nächste Sync sie zurückbrächte).
  `api/ride_files.py` liest die Dateien in eine Form (`ParsedRide`), deren Punkte
  `stream_data()` in die Form von Stravas Streams bringt — Wind, Regen und Verschleiß
  rechnen damit unverändert. Geplante Routen ohne Zeitstempel werden abgelehnt
  (`no_timestamps`), Größe und Punktzahl sind begrenzt. `api/ingest.py` legt die Fahrt an:
  `start_date` als **Ortszeit, als UTC beschriftet** (wie Stravas `start_date_local`), die
  Zone aus dem Startpunkt (`timezonefinder`), sonst die des Clients, sonst Europe/Berlin.
  Danach `services.enrich_ride()` — **dieselbe Funktion wie beim Strava-Import** für
  Wetter, Wind, Regen, Stream und Verschleiß. Die Originaldatei liegt in
  `RideFileStorage` unter `RIDE_FILES_ROOT`: ohne URL, nie ausgeliefert, mit der Fahrt
  gelöscht (`signals.py`). Darum führt `RideSerializer` seine Felder ausdrücklich und
  `RideAdmin` blendet die Datei aus.
  Abgelegt wird sie gepackt, lesen und schreiben geht nur über `ride_source.py` (Altfahrten liegen
  noch ungepackt da).
  **Ganze Archive** (`api/bulk_import.py`): das Frontend sucht die Radfahrten auf dem Gerät heraus und schickt
  sie einzeln, aber mit `bulk=true`. Dann legt der Import die Fahrt nur an (Messreihe auf 2.000 Punkte
  ausgedünnt, nie zu Strava), und `settle_later()` rechnet Verschleiß und Wetter **einmal**, 45 s nachdem
  die letzte angekommen ist (Task `settle_bulk_import`, ältere Aufträge merken, dass sie überholt sind).
  `POST /api/activities/import/check/` sagt vorher für bis zu 500 Fahrten, welche schon da sind, mit
  denselben Regeln wie `find_matching_ride()` und zwei Abfragen.
  **Nur Radfahrten:** nennt die Datei eine andere Sportart (`api/ride_sport.py`, im Frontend kopiert nach
  `ride-sport.ts`), kommt 400 `not_cycling`; `any_sport=true` nimmt sie trotzdem. Tagesprotokolle und
  Einstellungen von Garmin sind auch FIT: 400 `not_an_activity`.
  **Die Fahrtenliste trägt nur einen Umriss** (`api/ride_outline.py`) und vom Wetter nur, was die Zeile braucht
  (`LISTED_WEATHER`): nach einem Archiv sind das schnell tausend Fahrten. Strecke und Wetter in voller Länge
  liefert die einzelne Fahrt.
  **Rollenfahrten:** `Ride.indoor` (`IndoorMount`: `direct` = Direktantrieb, `wheel_on` =
  Hinterrad auf der Rolle, leer = draußen), beim Import aus dem Radcomputer mitgeschickt. Die
  Position wird dann verworfen (kein Wetter, kein Wohnort), die Messreihen bleiben am
  `RideStream`, Aero lässt sie aus. Von Strava kommt nur „Rolle“ (`trainer` oder `VirtualRide`),
  der Aufbau aus `RadcomputerSettings.trainer_mount` (`services.indoor_mount()`). `PATCH
  activities/<id>/` mit `indoor` korrigiert es: `set_indoor()` verwirft das Wetter oder holt es
  nach. **`add_weather()` fragt für Rollenfahrten nie ab**, `recompute_wind` lässt sie aus. Welche
  Teile sie verschleißen, regelt `app_maintenance/api/usage.py`.
  **`api/ride_matching.py::find_matching_ride()` ist die einzige Stelle, die entscheidet,
  ob eine Fahrt schon da ist**: `external_id`, sonst Startzeit ± 2 min (UTC; Altfahrten
  über Ortszeit) und Strecke ± 5 %. Beim Datei-Import → 409 `duplicate_ride`, beim
  Strava-Import → nur verknüpfen (siehe unten).
  **Was von selbst kommt** (`AUTOMATIC_SOURCES`: Gesundheitsdaten des Telefons und Wahoo), ist oft eine zweite
  Aufzeichnung derselben Fahrt, weil Uhr oder ELEMNT mitlaufen. Für sie gilt zusätzlich `find_overlapping_ride()`: liegt die halbe kürzere
  Fahrt in einer vorhandenen, ist es dieselbe. Bei einer Datei, die jemand aussucht, rät der Import nicht.
  Die Store-App liest die Gesundheitsdaten und schickt eine TCX, der Server spricht nie mit Apple oder Google;
  `device_name` nennt die App oder Uhr, aus der die Fahrt kommt.
  **`api/ride_figures.py` ist die einzige Quelle für Fahrzeit, Höhenmeter und Leistung**
  (`Ride.moving_time`, `ascent_m`, `avg_watts`; leer = unbekannt, nie geschätzt): von Strava
  `figures_from_strava()` (Watt nur bei `device_watts`, sonst ist es Stravas Schätzung), aus
  Dateien die Werte der FIT-Sitzung, sonst `measure()` aus den Messreihen (2 m Hysterese wie im
  Radcomputer). Altfahrten: Strava-Fahrten füllt der nächste Sync (`fill_missing_figures()`,
  **nur leere dieser drei Felder**, Name und Rad bleiben, wie der Nutzer sie geändert hat),
  eigene `manage.py backfill_ride_figures [--athlete] [--dry-run]`, gehört zum Deploy.
  **Upload zu Strava** (`api/strava_upload.py`, Model `StravaUpload` je Fahrt, Task
  `upload_ride_to_strava`): erst speichern, dann im Hintergrund hochladen (Datei →
  `POST /uploads` mit der `external_id`, Fahrt ohne Datei → `POST /activities`), mit
  Backoff nachfragen, am Ende `strava_id` setzen und Rad/Radtyp/Feed per
  `PUT /activities` nachtragen. Automatisch nach `Profile.auto_upload_to_strava`, je Fahrt
  abwählbar (`upload_to_strava`), erneut über `POST activities/<id>/strava-upload/`.
  **Bearbeiten geht auch an Strava:** `push_ride_edit()` überträgt Name, Rad und Rolle im
  selben Request; die Antwort nennt in `strava_update`, was daraus wurde (`done`,
  `bike_unknown`, `scope_missing`, `strava_not_connected`, `failed`, `null` = liegt nicht dort).
  Hier ist immer schon gespeichert; derselbe PATCH noch einmal ist der erneute Versuch.
  „duplicate of activity N" von Strava (das Gerät hat sie selbst hochgeladen) → verknüpfen
  statt Fehler. **Kein Duplikat beim Zurückmelden:** Webhook, voller Sync und Radcomputer
  laufen alle durch `sync_activity_to_db`, das zuerst `link_to_local_ride()` versucht (unter
  einer Zeilensperre auf das Profil) und eine passende lokale Fahrt nur verknüpft.
  Importiert ein schnellerer Webhook doch eine Kopie, entfernt `link_ride_to_strava()` sie.
  Ob Strava die `external_id` bei `GET /activities` unverändert zurückgibt, ist nicht
  dokumentiert und nicht gegen das echte Strava geprüft — deshalb trägt der Zeitabgleich.
  **Trennen** (`DELETE /api/strava/connection/?confirm=true`, ohne `confirm` 400 mit
  `strava_rides`; dazu der Webhook bei Widerruf, `object_type=athlete`,
  `updates.authorized=false`): Stravas API Policy verlangt, über die API bezogene Daten zu
  löschen → Fahrten mit `source=strava` weg, eigene bleiben (nur entknüpft), Zugriff bei
  Strava widerrufen, Bestätigung per Mail (`strava_disconnected.html`, Pflicht laut Policy).
  **Der Verschleiß bleibt exakt stehen** (`api/ride_removal.py`, auch für Wahoo): vorher je Teil
  `prior_km`/`prior_weather_km` um den Strava-Anteil erhöht, und — sonst würde eine fällige
  Kette wieder grün — `ComponentCheck.carried_km` (km nach der letzten Prüfung) und
  `MaintenanceInterval.carried_km` (km seit der letzten Erledigung, gebunden an
  `carried_km_baseline`; eine neue Erledigung zählt ohne Übertrag); dasselbe für die
  Wetter-Achse in `ComponentCheck.carried_weather_km`. Ein Webhook-`delete` auf
  eine eigene Fahrt entknüpft sie nur.
  **Auf Strava gelöscht** (`api/strava_deleted.py::forget_strava_activity()`): Strava-Fahrten
  weg, eigene entknüpft, Räder neu gerechnet. Policy §6.3 verlangt das binnen 48 h, §6.2
  sofort, wenn Strava eine Aktivität nicht mehr liefert. Regelweg ist der Webhook; der
  Stream-Backfill nimmt dieselbe Funktion, wenn Streams **und** die Aktivität selbst 404
  liefern. Der Voll-Sync löscht nichts (er liest nur die Liste).
  `Ride.device_name` = Aufzeichnungsgerät laut Strava, für die Garmin-Kennzeichnung
  (Policy §4.4); nur die Detail-Abfrage (Webhook) liefert es, ein späterer Listen-Sync
  überschreibt es nicht.
  `api/services.py`: `StravaSyncService` (Bikes + paginierte Activities),
  `StravaImportService.sync_activity_to_db` (**nur Radfahrten**: `is_cycling_activity()`
  prüft `sport_type` bzw. `type` gegen `CYCLING_SPORT_TYPES`, Lauf/Schwimmen/... werden
  übersprungen, bevor irgendetwas passiert — gilt für Voll-Sync, Webhook und Radcomputer,
  die alle hier durchlaufen; Abgleich mit lokalen Fahrten → Polyline-Decode
  → Shapely-RDP-Simplify → Gear-Matching → Streams → `enrich_ride()`), `WeatherService`,
  `build_ride_summary_prompt` (baut den Prompt für die optionale KI-Fahrt-Zusammenfassung,
  nutzt denselben `app_maintenance.api.ai_providers.get_ai_provider()` wie die
  Wetter-Verschleiß-Erklärung — App-Grenze bewusst überschritten statt dupliziert).
  Celery-Tasks `run_strava_sync` (nimmt die Id der `StravaConnection`) und
  `upload_ride_to_strava` in `api/tasks.py`. Management-Command `recompute_wind.py`
  (Backfill, `--dry-run`) — rechnet `weather_data` inkl. Windrichtung und
  `RideStream.avg_headwind` neu, auch für Fahrten ohne GPS-Stream (Wind dann grob).
  **`WeatherService.get_historical_weather` fragt mit `timezone=auto`**: `Ride.start_date`
  ist Stravas `start_date_local`, also Ortszeit trotz `Z`. Ohne den Parameter kamen die
  Stunden in UTC, und das Wetterfenster jeder Fahrt lag um den UTC-Abstand daneben (Winter
  1 h, Sommer 2 h zu spät) — Regenfahrten erschienen trocken. **`api/ride_rain.py` ist die
  einzige Quelle für „wie nass war diese Fahrt"** (`ride_precipitation()`): bevorzugt
  `weather_data["ride_rain"]` (15-Minuten-Werte der Historical-Forecast-API, nativ nur in
  Mitteleuropa/Nordamerika), sonst die Stundenwerte, gewichtet mit dem Anteil der Fahrt an
  jeder Stunde. Liste, Detail, Karte (`apply_ride_rain()`), Verschleiß und KI-Texte lesen
  daraus. Abgefragt wird **der Startpunkt**, das deckt `weather_consent_at` ab. Punkte entlang
  der Strecke (je Viertelstunde einer, auf ~1 km gerundet, max. 12 je Fahrt) gehen nur mit der
  eigenen Einwilligung `Profile.route_weather_consent_at` raus, die auf der
  Wetter-Einwilligung aufbaut und mit ihr endet; geprüft wird in
  `WeatherService.get_ride_rain()` direkt vor dem Aufruf. Gespeichert werden nur Regenwerte.
  Altfahrten bekommen `ride_rain` durch `recompute_wind` (für den Backfill mit `--pause`, wegen
  der Limits von Open-Meteo), danach `recompute_weather_wear`.
  **Für den Verschleiß zählt aber nicht die Regenmenge, sondern ob die Straße nass war:
  `api/road_wetness.py::ride_wetness()` ist die einzige Quelle für den Regenfaktor.** Je
  Viertelstunde der Fahrt eine Stufe (trocken 0, Niesel/leicht 1.0, mäßig ab 1 mm/h 1.5,
  stark ab 4 mm/h 2.0), dazwischen nasse Straße ohne Regen (bis 0.5). Die Straße ist ein
  Wasserfilm, den Regen füllt und eine vereinfachte Penman-Verdunstung aus Sonne
  (`shortwave_radiation`), Temperatur, Luftfeuchte (`relative_humidity_2m`) und Wind
  leert — ein Sommerschauer ist nach einer Stunde weg, eine graue Novemberstraße bleibt
  den Tag über nass. Der Regenfaktor ist der zeitgewichtete Mittelwert, die Dauer steckt
  also im nassen Anteil der Fahrt. Damit ein Guss vor dem Losfahren zählt, holt
  `get_historical_weather` ab dem Vortag, und `weather_data["before"]` speichert
  `LOOKBACK_HOURS` Stunden vor dem Start (nur Wetterwerte). Altfahrten ohne diesen Block
  rechnen mit trockener Straße beim Start, bis `recompute_wind` und danach
  `recompute_weather_wear` gelaufen sind — beides gehört zum Deploy dieser Änderung. Die
  Konstanten sind Startwerte wie die Sensitivitäten, nicht gemessen.
  Mit `auto` liefert
  Open-Meteo Ortszeit ohne Zone, `_to_aware()` liest beide Seiten als „UTC“. Altfahrten
  korrigiert erst `recompute_wind`, danach `recompute_weather_wear` (der Wetter-Verschleiß
  hängt an `weather_data`) — beides gehört zum Deploy dieser Änderung. `GET /api/activities/<id>/` liefert neben
  `geo_json_full` (nur noch für die Bounds) das Feld `wind_segments`: eine
  GeoJSON-FeatureCollection mit einem Feature je Abschnitt
  (`headwind`/`wind_direction`/`bearing`/`precipitation`), die das Frontend direkt
  rendert — die Karte interpoliert selbst nichts mehr.
  `GET /api/activities/<id>/wear-impact/?refresh=true` liefert, was **diese eine Fahrt**
  die Komponenten gekostet hat (siehe `app_maintenance`); der Endpoint gibt die Zahlen
  auch dann zurück, wenn die KI ausfällt (`ai_unavailable: true` statt 503) — der
  Erzähltext ist die Zugabe, die Zahlen sind die Aussage. `?numbers_only=true` fragt nie
  eine KI (Zahlen plus höchstens gültiger Cache); damit lädt die Fahrt-Seite von selbst.
  `GET /api/activities/<id>/after-ride/` (`after_ride()`, **frei**, kein Pro) ist die Antwort
  direkt nach dem Speichern am Lenker: das Teil, das das Wetter am meisten getroffen hat, und
  was am Rad ansteht, `new` = erst durch diese Fahrt. Rechnet die noch nicht von Celery
  nachgezogenen Wetter-km selbst dazu, damit die Antwort vor und nach dem Task gleich ist.
  `GET /api/activities/<id>/picture/` (`api/ride_picture.py`, frei) liefert, was das Bild der
  Fahrt zum Teilen braucht: Höhenprofil über die Strecke (gleiche Abstände, damit eine Pause
  oben kein Plateau wird), höchster Punkt, Form der Strecke, UTC-Zeiten, Rad. Gezeichnet wird im
  Browser. Fahrten aus Strava: 403 `strava_data_private` (§5.10, `strava_sharing_response()`).
  Endpoint `GET /api/activities/<id>/summary/?refresh=true`
  liefert eine gecachte KI-Zusammenfassung der Fahrt (Distanz/Dauer/Wetter/Gegenwind);
  Cache-Felder `Ride.ai_summary`/`ai_summary_generated_at`, keine Staleness-Prüfung nötig
  da Ride-Zahlen nach dem Import unveränderlich sind (anders als beim Bike-Zustandsbericht).
  Das Frontend nutzt ihn nicht mehr (der Text aus `wear-impact/` beschreibt Fahrt und
  Verschleiß zusammen); er bleibt für ältere Store-Apps.
  **`api/aero.py` ist die einzige Quelle für Aerodynamik** (CdA, Vergleich von
  Sitzpositionen); der Radcomputer rechnet live mit einer markierten Kopie
  (`core/aero.ts` im Frontend, dasselbe Testbeispiel 250 W/36 km/h → 0,3513). Leistungsbilanz
  je ~20-s-Fenster, nur „ruhige“ Fenster zählen (≥ 22 km/h, ≥ 100 W, ±2 %, gerade, kaum
  Beschleunigung, 10 s nach dem Umsitzen verworfen). **Die Hauptaussage ist der Vergleich
  zweier Positionen, nicht der absolute CdA:** 1 m/s Fehler im Modellwind verschiebt den CdA
  bei 30 km/h um ~25 %, mehr als Bremsgriffe gegen Unterlenker. Innerhalb einer Fahrt sind
  Leistungsmesser, Masse, Rollwiderstand und der Fehlervektor des Modellwinds aber gleich
  und kürzen sich heraus — **nur wenn beide Positionen in derselben Richtung und zeitlich
  nah gefahren werden** (hin als Gegen-, zurück als Rückenwind; „Bremsgriffe hin,
  Unterlenker zurück“ läge ~60 % daneben). Deshalb vergleicht `_compare()` nur in Fächern
  gleicher Richtung (45°) und Zeit (30 min); ohne gemeinsames Fach `no_common_direction`
  statt einer Zahl. Der absolute CdA kommt aus `_fit()`: je Position ein CdA plus **ein**
  Windfehler-Vektor `(a, b)` für die Fahrt, Gittersuche ±4 m/s (ohne Wetter ±6). Bestimmbar
  nur, wenn eine Position selbst in mehreren Richtungen gefahren wurde, **ohne Marken in
  mindestens drei** — bei zwei Richtungen verschwände ein Wechsel an der Kurve im Wind
  (beim Durchklicken stand so „CdA 0,13, Windmodell 4,8 m/s daneben“). Werte außerhalb
  0,15–0,7 m² → `implausible`, erkannte Wechsel ohne Marken → `positions_unclear`. Erkannte
  Wechsel (`suggestions`) brauchen ≥ 6 % und ≥ 3 Standardfehler je vier ruhige Fenster
  davor und danach in derselben Richtung. Positionsmarken `Ride.aero_positions`
  (`[{t, key, name}]`, Sekunden ab Start, `validate_markers()`), aus dem Radcomputer per
  `activities/import/` (Feld `aero_positions`, JSON-Text im Multipart) oder nachträglich per
  `PATCH activities/<id>/`; **keine Runden**, die gingen zu Strava. Schlüssel fest
  (`POSITION_NAMES`: hoods/drops/tops/aerobars), Namen und Grundposition (erste der Liste)
  aus `RadcomputerSettings.aero_positions`. Masse = `Profile.rider_weight_kg` (sonst 75) +
  `Bike.weight_kg` (sonst Vorgabe je Radtyp), Crr je Radtyp; `mass_assumed` sagt, ob
  geschätzt. Rohdaten dafür an `RideStream` (`altitude`/`watts`/`velocity`/`distance`/`temp`,
  je Punkt wie `latlngs`; Strava-Streams-Abfrage und Datei-Parser liefern sie,
  `services.raw_stream_fields()` nimmt nur passende Längen). Altfahrten:
  `manage.py backfill_ride_streams` (Datei-Fahrten aus der Originaldatei ohne Aufruf nach
  außen, Strava-Fahrten mit `--pause`). Endpoints `GET activities/<id>/aero/?refresh=true`
  (Ergebnis an `Ride.aero_result` gecacht, Schlüssel aus Version, Masse, Marken, Namen und
  Wind) und `GET activities/aero-history/?bike=` (Grundposition über die letzten Fahrten).
  Ohne Einwilligung, weil nichts das Haus verlässt. Bekannte Grenze: die GPS-Höhe des
  Radcomputers rauscht (2 m über 20 s ≈ 80 W); Bezug und Anzeige mitteln deshalb.
- **`app_maintenance`** — Kern-Domäne Verschleiß-Tracking. Ein Bike besteht aus
  **Baugruppen** (`BikeAssembly`), jede Baugruppe bündelt ihre `ComponentSlot`s
  (physische Verschleißteile) und `MaintenanceInterval`s (Verbrauchsmaterial/Pflege
  ohne "Zustand"). Models: `Bike`,
  `ComponentGroup` (Katalog-Blueprint einer Baugruppe, z.B. "Laufrad vorne"/"Antrieb" —
  verbindet mehrere `ComponentTemplate`s; `category`/`applicable_bike_types`/`sort_order`/
  `recommended` steuern UI-Filter + den Neu-Bike-Stepper; bewusst generisch, weitere
  Gruppen rein über Admin/Migration anlegbar; voller Satz in Migration `0016` geseedet),
  **`ComponentGroup.kind` trennt zwei Dinge, die vorher beide „Baugruppe" hießen:**
  `assembly` = physische Einheit, die man am Stück ab- und aufzieht (nur die beiden
  Laufradsätze); `area` = Teile am selben Ort, die unabhängig verschleißen (Bremsbeläge
  3.000 km neben Bremsscheibe 15.000 km neben Bremsflüssigkeit 730 Tage; Kette 2.000 km
  neben Kurbel 30.000 km). **Ein Bereich hat je Rad genau eine (nicht ausgemusterte)
  Instanz**: ein zweiter `POST assemblies/` → 400 `area_exists` (mit `assembly_id` der
  vorhandenen), `restore/` neben einer vorhandenen ebenso, `activate/` zwischen zwei
  Bereichen → 400 `not_an_assembly`, und `available_groups` bietet einen belegten Bereich
  gar nicht erst an. Zwei Belag-Sätze sind **zwei Teile im selben Platz**, nicht zwei
  „Bremse hinten" — früher der einzige Weg, sie abzubilden; Migration `0025` hat solche
  Zwillinge zusammengelegt, `0027` die ungruppierten Reste (`test_merge_area_twins.py`).
  Welcher Belag zu welchem Laufrad gehört, regeln die **Kopplungen** (siehe unten).
  **`MountPosition`** (`ComponentGroup.position`/`ComponentTemplate.position`) macht
  vorne/hinten zu einem Feld. Vorher stand die Seite nur im Freitext-Namen und wurde im
  Frontend-Diagramm per `display_name.includes('vorne')` wieder herausgelesen: ein
  umbenannter Slot verlor damit seine Position (Fallback war das *Vorderrad*), und die
  **Kassette** trug „hinten" nie im Namen — sie saß nur wegen einer zweiten, unabhängigen
  Regel hinten, während Migration `0020` sie gruppenseitig nach „Laufrad hinten" verschob
  und ihre `category` `drivetrain` blieb. Drei Quellen, keine maßgeblich. Backfill und die
  Ausnahmen (Kassette, Freilaufkörper, Schaltwerk, Umwerfer, ...) in Migration `0023`;
  das Diagramm liest jetzt `template_detail.position`.
  `BikeAssembly` (per-Bike-Instanz einer `ComponentGroup`: eigener `name`, `installed_at`,
  `status` — **mehrere Instanzen je `(bike, group)` sind erlaubt** (Sommer-/Winter-LRS,
  nur bei `kind=assembly`), aber max. eine *aktive*. Der Zustand steckt in **einem** Feld
  (`AssemblyStatus`: `active` = am Rad; `parked` = abgezogen, aber nicht entsorgt —
  Komponenten bleiben `status=mounted`, weil sie ja weiter auf dem Laufradsatz sitzen,
  sammeln aber keine km; `retired` = ausgemustert, die montierten Teile werden mit
  ausgemustert, `retired_at` hält das Datum). Bis
  Migration `0022` war das eine Kodierung über zwei Felder (`is_active` + `retired_at`),
  die jede Lesestelle kennen musste. `is_active`/`is_parked`/`is_retired` sind seither
  abgeleitete Properties — im API-Response bleiben `is_active`/`is_parked` erhalten, weil
  das Frontend-Model sie voraussetzt. Die Invariante hängt jetzt an einem **partiellen
  Unique-Constraint** (`uniq_active_assembly_per_bike_group`, `condition=status=active`);
  `clean()` liefert nur noch die verständlichere Meldung, garantiert aber nichts — es lief
  nie gegen eine Race zwischen zwei Requests. `status`/`retired_at` sind über
  `PATCH assemblies/<id>/` bewusst **read-only**: ein Wechsel muss über
  `activate`/`retire`/`restore` laufen, sonst stimmten die Nutzungszeiträume nicht mehr.
  `BikeAssembly.objects.active()`/`.parked()`/`.retired()` als Queryset-Helfer;
  `compute_km()`/`worst_status()`/`open_period()`/`sync_usage_period()`/
  `pull_first_period_back()` als Fat-Model-Methoden. **Kopplungen:**
  `linked_assemblies` (symmetrisch, Vorder- + Hinterrad eines Satzes) und
  `linked_components` (einzelne Teile aus Bereichen, z.B. die Carbon-Beläge zum
  Carbon-Laufrad) legen fest, was beim Aufziehen mitwechselt — gesetzt über
  `PUT assemblies/<id>/links/`, geprüft in `lifecycle.set_links()` (nie zwei Laufräder
  derselben Seite, auch nicht über Ketten von Kopplungen; je Slot nur ein Teil; Teile
  auf einem Laufrad wechseln ohnehin mit und sind nicht koppelbar)),
  `AssemblyUsagePeriod` (Zeitraum, in dem eine Baugruppe tatsächlich am Rad war:
  `started_at`/`ended_at` auf der Uhr der Fahrten, offene Periode = aktuell montiert,
  max. eine je Baugruppe und nur bei `status=active`. Grundlage für `assembly_km` und
  dafür, dass ein Teil nicht in eine Zeit zurückdatiert werden kann, in der die
  Baugruppe im Keller lag),
  `ComponentUsagePeriod` (dasselbe je Teil: **daran hängen die km jeder Komponente**.
  Beim Parken einer Baugruppe enden die Zeiträume ihrer Teile, beim Aufziehen beginnen
  neue — ein Teil kann so auch auf ein anderes Laufrad umziehen, ohne seine
  Vergangenheit zu verlieren). Beide Zeitraum-Arten hält `save(usage_at=...)` selbst
  konsistent (`sync_usage_period()`: offener Zeitraum genau dann, wenn das Ding gerade
  km sammelt) — auch für Objekte aus Admin oder `seed_dev_data`. Die alten
  Tacho-Schnappschüsse (`distance_at_install`/`distance_at_retire`,
  `started_distance_km`, `carried_over_*`, `last_done_distance_km`) sind mit den
  Migrationen `0024`–`0026` entfallen; `0025` hat den Bestand so übertragen, dass sich
  keine angezeigten km verschoben, außer wo sie vorher falsch waren,
  `ComponentTemplate` (Katalog, Fixture `fixtures/component_templates.json`,
  optionales FK `group`; `maintenance_kind` `part`|`consumable` — `consumable` wird als
  `MaintenanceInterval` statt als `Component` instanziiert; `default_in_group` = Vorauswahl
  im Baugruppen-Dialog), `ComponentSlot`
  (Position innerhalb einer `BikeAssembly`, FK `assembly` null=alt/ungruppiert;
  bedingte Unique-Constraints `(assembly, template)` bzw. `(bike, template)` statt des
  früheren `unique_together`), `Component` (physisches Teil; Zustand in **einem** Feld
  `status` = `ComponentStatus` `mounted` | `spare` (abgenommen, liegt im Regal) |
  `retired` (verschlissen/entsorgt, `retired_at` gesetzt) — analog zu `AssemblyStatus`.
  Vorher gab es nur „montiert ja/nein", ein abgenommener guter Reifen und ein
  weggeworfener waren nicht zu unterscheiden. `is_mounted`/`is_spare`/`is_retired` sind
  abgeleitete Properties, also **nicht** filterbar — in Querysets
  `Component.objects.mounted()`/`.spare()`/`.retired()` bzw. `status=ComponentStatus.MOUNTED`
  nehmen. Höchstens ein montiertes Teil je Slot garantiert der partielle
  Unique-Constraint `uniq_mounted_component_per_slot`, `clean()` liefert nur die Meldung.
  `installed_at` = Tag des **ersten** Einbaus (bleibt bei späteren Wechseln stehen, daran
  hängt die Tage-Achse); `prior_km`/`prior_weather_km` = was das Teil schon hatte, bevor
  es erfasst wurde (gebraucht gekauft), wird auf beide Achsen addiert;
  `weather_wear_km`/`weather_wear_ride_count`/`weather_wear_computed_at` — von
  `WeatherWearService` befüllt, nie live berechnet),
  `MaintenanceInterval` (Verbrauchsmaterial/Pflege: `interval_km`/`interval_days` +
  `last_done_at`/`km_baseline_at` — ab diesem Zeitpunkt zählen die km, leer = ab dem
  Morgen von `last_done_at`; hängt das Intervall an einer Baugruppe, zählen nur deren
  Zeiten am Rad. `status(ledger, as_of=None)` spiegelt `compute_wear`; "Erledigt" = neuer
  `MaintenanceLog` + Baseline-Reset, kein Zustand-%; ein nachgetragener älterer Termin
  setzt nichts zurück, `DELETE intervals/<id>/log/` nimmt den letzten exakt zurück),
  `MaintenanceLog` (Historie der Erledigungen), `WeatherSensitivityCoefficient`
  (Regen/Hitze/Kälte/Wind-Gewichtung je `ComponentCategory`, geseedet in Migration `0006`
  bzw. für neu hinzugekommene Kategorien in Folgemigrationen wie `0011`,
  das Regengewicht von Antrieb und Bremsen lässt sich kalibrieren, siehe `api/calibration.py`; die
  Landing-Page rechnet ohne Anmeldung und hält eine Kopie von Formel und Startwerten in
  `kudos_care_frontend/.../app-landing/models/wear-formula.ts`, Änderungen dort nachziehen),
  `ComponentCheck` (Log eines Checks/Release, optional `condition_pct` + Snooze;
  `baseline_moment()` = ab hier zählen die km für den Warn-Status neu, plus `carried_km`
  für km, deren Fahrten beim Trennen von Strava gelöscht wurden. **`condition_pct` begrenzt,
  was danach noch übrig ist** (`limit_after_check()`: „noch 20 %“ = 20 % der Lebensdauer ab der
  Prüfung, 0 % = sofort fällig), außer der Nutzer legt mit `snooze_km`/`snooze_days` selbst
  fest, wann er wieder prüft. Zustand kommt als Messwert (`measure_kind`/`measure_value`,
  Umrechnung nur in `measurement.py`; welche Messung ein Teil hat, sagt
  `ComponentTemplate.measure_kind`), `shown_wear_pct` hält fest, was die App dabei anzeigte.
  Die Wetter-km bei der
  Prüfung rechnet `WeatherWearService._refresh_check_baselines()` bei jedem Recompute nach,
  sonst machten nachgetragene Vor-km ein freigegebenes Teil wieder rot.
  `previous_notified_status` merkt sich den Mail-Dedupe fürs Zurücknehmen;
  `DELETE components/<id>/check/` nimmt die letzte Prüfung zurück).
  `AthleteMixin` (`api/views.py`) scoped alle Querysets auf das Profil des eingeloggten
  Users (`app_auth/profiles.py::profile_for()`).
  **Query-Konventionen** (abgesichert durch `test_query_counts.py`, siehe Testing): die
  Bike-Endpoints dürfen nicht mit der Slot-Anzahl skalieren. Drei Regeln dahinter:
  (1) `Bike.total_distance_km` ist ein Property mit eigener `aggregate(Sum)`-Query —
  Querysets holen den Wert stattdessen per `Bike.objects.with_total_distance()` als
  Annotation (`_total_distance_m`), Serializer über den Helper
  `api/serializers.py::bike_total_km(context, bike)`, der ihn je Request cacht; nie
  direkt in einer Schleife über Slots/Intervalle lesen. (2) Ein
  `prefetch_related("rides")` auf `Bike` ist **falsch** — es lädt je Fahrt
  LineString-Track und `weather_data`-JSON, die kein Serializer anfasst; die Distanz
  kommt aus der Annotation. (3) `ComponentSlot.mounted_component` iteriert bewusst
  `components.all()` statt `.mounted()`, weil ein `.filter()` auf einem
  prefetchten Related-Manager den Prefetch-Cache umgeht. Die km aller Teile kommen aus
  **einem** `RideLedger` je Request und Bike (`serializers.ride_ledger(context, bike_id)`,
  kumulierte km je Fahrt, Abfrage per Bisektion), nie aus einer Query je Teil.
  Prefetch-Ketten brauchen
  entsprechend `slots__template__group` (für `ComponentTemplateSerializer.group_name`)
  und `slots__components__checks`; Baugruppen-Ketten zusätzlich `slots__bike`, da Django
  bei diesem Pfad nur `slot.assembly` zurückcacht.
  Die Ampel hat **eine** Quelle, `models.py`: `WarnLevel` (die vier Konstanten),
  `warn_status_from_ratio()` (Ratio → Status, ≥1.0 critical, ≥0.8 warn) und `worst_of()`
  (schlechtester aus mehreren). `worst_of()` ist die einzige Stelle, an der aus mehreren
  Ampeln eine wird — Achsen einer Komponente, Slots+Intervalle einer Baugruppe, Baugruppen
  eines Bikes; vorher stand dieselbe Prioritätsschleife viermal ausgeschrieben da, und
  `api/serializers.py` hatte mit `WarnStatus` zusätzlich einen zweiten Namen für dieselben
  vier Konstanten. In der Prioritätsordnung steht `unknown` bewusst hinter `ok`: ein Teil
  ohne Datenbasis soll die Bike-Ampel nicht schönen, aber auch keine Warnung erfinden.
  `compute_wear(component, ledger, as_of=None, extra_km=0.0)` kombiniert
  km-/Tage-/Wetter-Achse zum schlechtesten Einzelwert. `as_of` (Default: heute) projiziert
  die Tage-Achse auf ein zukünftiges Datum, `extra_km` (geschätzte Strecke der nächsten
  Fahrt) zählt auf km- und Wetter-Achse mit Faktor 1 — beides für Fahrt-Vorhersage-Mail
  und Prognose. Ohne `extra_km` sah die Vorhersage km-begrenzte Teile nie kommen.
  **`wear_basis`** (`unit`/`used`/`limit`/`weather`/`tacho`/`since_check`, `deciding_axis()`) ist
  die Achse, die den Status bestimmt, in Zahlen. `tacho` sind auf der Wetter-Achse die
  gefahrenen km desselben Zeitraums (sonst `null`); der Wetteraufschlag neben `used` kommt nur
  daraus, nie aus `weather_wear_km - wear_km`, das zählt immer ab dem Einbau. Jeder Text „noch X“/„X drüber“ in App und Mail
  kommt daraus, nie aus `wear_km` gegen `effective_warn_km` — sonst steht nach einer
  Freigabe „863 km drüber“ neben Grün. „Wieder prüfen in X km“ gilt auch für die
  Wetter-Achse.
  **Bremsen gehören ans einzelne Rad, nicht an den Radtyp:** `Bike.front_brake`/`rear_brake`
  (`BrakeType`: `disc` | `disc_cable` | `rim` | `rim_bb` = Felge am Tretlager, nur hinten;
  leer = nicht angegeben). Gelesen wird immer `Bike.brakes` (`{"front", "rear"}`): Angabe,
  sonst aus den montierten Teilen, sonst Vorgabe je Typ. Bild und Bremspunkte im Frontend
  hängen daran. `ComponentTemplate.brake_types` sagt, zu welchen Bremsen ein Teil passt;
  ist es gesetzt, entscheidet `template.fits(bike_type, brakes)` nach der Bremse statt nach
  `applicable_bike_types` (vorher bekam ein Zeitfahrrad gar keine Beläge angeboten). Gilt für
  `GET groups/?bike_id=`, `available_groups`, `group_detail` und Kudo. Migration `0037` setzt
  die Werte im Katalog; die Fixture bleibt ohne das Feld, weil Migration `0002` sie lädt.
  **Am Tretlager (`rear_brake=rim_bb`) zählt Regen für die Teile der Hinterradbremse stärker**
  (`services.coefficient_for()`, `BOTTOM_BRACKET_BRAKE_RAIN_EXTRA` = +0.2 aufs Regengewicht;
  Richtwert, keine Messung). Wer Gewichte je Teil braucht, geht darüber, wer eine Zahl je
  Kategorie braucht, über `bike_coefficients()`: dort und in `ride_wear_breakdown` gilt der
  Wert des am stärksten betroffenen Teils. Ein Wechsel von/zu `rim_bb` rechnet das Rad sofort
  neu; Bestandsräder brauchen nach dem Deploy einmal `recompute_weather_wear`.
  **Rolle:** `ComponentTemplate.wears_indoor` (`IndoorWear`: `always` | `wheel_on` = nur auf der
  Reifenrolle | `never`) und `usage.counts_indoor()` sind die einzige Regel, für welche Teile eine
  Fahrt mit `Ride.indoor` zählt: Antrieb immer, Kassette/Hinterrad nur `wheel_on`, Vorderrad,
  Bremsen, Federung nie. Gelesen in `RideLedger` (eine Summe je Wert), `rides_of()` und
  `ride_wear_breakdown()`; wer km je Teil zählt, muss `wears` mitgeben. Intervalle nehmen den Wert
  ihrer Vorlage, sonst der Baugruppe; eigene Vorlagen leiten ihn aus Kategorie und Seite ab. Neue
  Katalogteile brauchen ihn in der Migration. Das Rad liefert `indoor_distance_km` als Anteil.
  **`api/usage.py` ist die einzige Quelle dafür, wann ein Teil am Rad war und wie viele
  km darauf fallen** (analog zu `app_dashboard/api/wind.py`). Die Regel ist ein Satz:
  **eine Fahrt gehört den Teilen, die zu ihrem Startzeitpunkt am Rad waren.** km werden
  nie gespeichert, sondern aus den Fahrten in den Nutzungszeiträumen live gezählt
  (`RideLedger.km_in()`, `component_km()`, `assembly_km()`, `interval_km_since_done()`;
  `clip_windows()` für die Baseline nach Prüfung/Erledigung). km- und Wetter-Achse zählen
  dadurch **dieselben** Fahrten; eine nachimportierte oder gelöschte Fahrt stimmt
  automatisch — vorher landete eine erst nach dem Reifentausch synchronisierte Fahrt beim
  neuen Reifen. Fenster sind halboffen (`start <= Fahrt < ende`), beim Tausch A → B gehört
  jede Fahrt genau einem Teil. **Die Uhr:** `Ride.start_date` ist Ortszeit mit `Z`, also
  liegen alle Zeiträume auf derselben Uhr (`ride_clock_now()`, Europe/Berlin als „UTC"
  beschriftet) — mit dem echten `timezone.now()` zählte die 10-Uhr-Fahrt, nach der man um
  11 Uhr den Reifen wechselt, zum neuen Reifen. `moment_for(day)`: heute = jetzt (die
  heutige Fahrt gehört noch zum alten Teil), ein vergangener Tag = ab dessen Morgen. Die
  **Tage-Achse bleibt bewusst außen vor** — Gummi und Dichtmilch altern auch im Keller,
  `wear_days` läuft über Parkzeiten hinweg weiter und bleibt erst beim Ausmustern stehen.
  `ComponentSlot.objects.on_bike(bike)` (bzw. `serializers.slots_on_bike()` für bereits
  geprefetchte Querysets) hält geparkte Baugruppen aus Bike-Ampel, Diagramm,
  Zustandsbericht und Warn-E-Mails heraus — sonst zählte ein Satz im Keller doppelt mit.
  `api/services.py`: `WeatherWearCalculator` (reine Formel: Wetter → Verschleiß-Multiplikator
  pro Ride, gedeckelt bei `MAX_MULTIPLIER` = 3; den Regenfaktor liefert
  `app_dashboard/api/road_wetness.py`; `ride_multiplier_detail()` gibt zusätzlich die Einzelbeiträge zurück,
  `ride_multiplier()` ist der dünne Wrapper darauf) + `WeatherWearService` (voller Recompute
  über die Fahrten in den Nutzungszeiträumen des Teils (`usage.component_windows()`),
  Fahrten aus einer Parkphase fallen also heraus; `recompute_bike()` rechnet **jedes je
  gefahrene** Teil neu, nicht nur die montierten — eine nachimportierte oder gelöschte
  Fahrt kann auch einen Reifen im Regal betreffen; ohne neue Zahlen bleibt der
  Zeitstempel stehen, daran hängt die Staleness der KI-Erklärung); außerdem
  `get_new_component_warnings()`/
  `get_predicted_unsafe_bikes()` als fachliche Grundlage für `app_notifications` (siehe dort).
  Celery-Task `recompute_weather_wear_for_bike` in
  `api/tasks.py`, getriggert nach jedem Ride-Import (Hook in
  `app_dashboard/api/services.py::sync_activity_to_db`); löst nach erfolgreicher
  Neuberechnung zusätzlich `app_notifications.tasks.check_component_warnings_for_bike` aus.
  `ride_wear_breakdown(ride)` beantwortet **„was hat diese eine Fahrt gekostet"**: je
  `ComponentCategory` den wetterbedingten Aufschlag (`extra_pct`, dominanter Treiber)
  und je Komponente `share_of_life_pct` (Anteil an der empfohlenen Lebensdauer). Die
  Rechnung war immer schon fahrtbezogen — persistiert wurde nur die Summe. Anders als
  `WeatherWearService` rekonstruiert das die **Historie**: berücksichtigt werden die zum
  Fahrtzeitpunkt am Rad waren (über ihre `ComponentUsagePeriod`s), nicht die heute
  montierten. KI-Erzähltext via `build_ride_wear_impact_prompt()` + Cache-Felder
  `Ride.wear_impact_summary`/`wear_impact_generated_at`, Staleness über
  `ride_wear_impact_is_stale()` (Komponenten seither geändert?).
  `attach_segment_wear(breakdown, segments)` hängt je Kategorie `segment_extra_km` an
  (Index = `wind_segments`-Feature-Index) — für den Verlauf „wo der Aufschlag entstand"
  auf der Fahrt-Seite. **Das verteilt nur, es rechnet nicht neu:** die Summe ist der
  `extra_km` der Kategorie. Die App rechnet je Fahrt aus dem gemittelten Stundenwetter;
  dieselbe Formel je Abschnitt ergäbe wegen Schwellen/Caps eine andere Summe, und die
  Seite nennte zwei Zahlen für eine Fahrt. Das Abschnittswetter bestimmt nur das Gewicht
  (`Länge × (Abschnitts-Multiplikator − 1)`, über
  `WeatherWearCalculator.conditions_multiplier_detail()`), ohne Abschnittswetter wird nach
  Länge verteilt.
  `next_ride_forecast(bike)` ist dieselbe Projektion für die **Dashboard-Prognose**
  (`GET bikes/<id>/next-ride/`): bei jedem Abstand und schon ab `warn` statt erst ab
  kritisch — die Mail ist der Alarm, das hier die Vorschau. Liefert Posten nur als
  `kind`/`id`/`status_today`/`status_then`, die Beschriftung macht der Client aus
  `assemblies/`. `is_overdue` kennzeichnet ein Rad, dessen Rhythmus schon überschritten
  ist (dann ist `predicted_date` heute, statt dass die App jeden Tag "heute" behauptet).
  `ride_day_weather(bike, day)` hängt an Prognose (`weather`) und Vorhersage-Mail einen
  kurzen **Wetterbericht für den Fahrtag**: Abruf in `app_dashboard/api/forecast_weather.py`
  (Open-Meteo, nur das Fahrfenster 8–20 Uhr Ortszeit, Ort = Startpunkt der letzten Fahrt,
  auf ~1 km gerundet, 1 h gecacht, Horizont 15 Tage). Die Stundenwerte haben die Form von
  `Ride.weather_data`, damit `weather_wear_note()` mit **derselben**
  `WeatherWearCalculator`-Formel sagt, was das Wetter fürs Rad heißt (stärkste betroffene
  Kategorie unter den montierten Teilen). Ohne Wetter-Einwilligung geht nichts raus
  (`status: consent_required`); `out_of_range`/`no_location`/`unavailable` erklären das
  Fehlen. Das Wetter verändert die Verschleiß-Projektion bewusst **nicht** — es ist eine
  Vorhersage über eine Vorhersage.
  **„Heute fahren?"** (`GET ride-window/` → `app_dashboard/api/ride_window.py`, frei, ohne Pro):
  das beste Zeitfenster für heute, oder morgen, wenn heute nichts mehr geht oder schon gefahren
  wurde, dazu der nächste gute Tag. Jede Stunde bekommt Störpunkte (Regen, nasse Straße aus
  `road_wetness.road_water()`, Kälte, Hitze, Wind, Dunkelheit); Gewitter, Schnee, Glätte und Sturm
  schließen sie aus. Übliche Startzeiten (Werktag und Wochenende getrennt) gehen vor, auch im
  Dunkeln. Reine Funktionen, getestet ohne Netz. **Open-Meteo nennt Regen und Wettercode am Ende der
  Stunde, für die sie gelten**, Temperatur und Wind sind Augenblickswerte. Ausgegeben werden nur
  Daten und Schlüssel, Sätze baut der Client; die Nachricht am Morgen hat ihre eigenen
  (`app_notifications/ride_tip.py`).
  `MaintenanceInterval.status()`/`usage_ratio()` haben dafür dasselbe `extra_km` wie
  `compute_wear()`; ohne das tauchte "Kette ölen alle 300 km" in keiner Prognose auf.
  `api/bike_assistant.py`: **„Kudo"**, der KI-Assistent fürs Bike-Anlegen.
  `suggest_models()` (Hersteller + Baujahr → Modellauswahl) und `suggest_setup()`
  (Modell → Vorbelegung für den Setup-Stepper). Beide gehen über
  `generate_json_researched()`, dürfen die Produktdaten also nachschlagen statt sie
  zu erinnern — genau dort ist eine erfundene Antwort am teuersten, weil sie plausibel
  aussieht. **Die Kette ist zweistufig:** `suggest_models()` liefert je Kandidat ein
  `spec`-Feld (Serienausstattung in Stichworten), der Client zeigt es bei der Auswahl
  an und schickt es beim Klick als `spec` an `suggest_setup()` mit. Schritt 2 ankert
  damit an genau dem Rad, das der Nutzer angeklickt hat, statt den Modellnamen ein
  zweites Mal zu interpretieren. Endpoints
  `POST maintenance/assistant/models/` und `POST maintenance/bikes/<id>/assistant/setup/`,
  beide `503` bei AI-Ausfall, damit das Frontend auf die manuelle Einrichtung zurückfällt.
  **Sicherheitsgrenze:** die KI bekommt den erlaubten Katalog im Prompt und darf nur
  daraus wählen; `_filter_to_catalog()` verwirft anschließend serverseitig jede
  `template_id`, die nicht zur Gruppe und zur richtigen `maintenance_kind` gehört —
  derselbe Schutz wie `views.py::_validate_assembly_items()`. Der Prompt allein ist keine
  Absicherung. Marke/Modell je Zeile sind dagegen echtes Modellwissen und damit ein
  bewusster Bruch mit „die KI erfindet nichts" — deshalb trägt jede Zeile ein
  `confidence`-Feld, und der Stepper weist sie als Vorschlag aus.
  **Ausstattungs-Prüfung:** `suggest_setup()` verlangt, dass das Modell erst ein
  `spec`-Objekt meldet (`drivetrain`, `electronic_shifting`, `belt_drive`, `tubeless`,
  `suspension`) und die Teile daraus ableitet. `_apply_spec_consistency()` prüft die
  Auswahl anschließend **serverseitig** dagegen (`SPEC_REQUIREMENTS`, namensbasiert wie
  `views.py::_interval_kind_for_template()`): Umwerfer bei 1x, Di2/AXS-Akku ohne
  elektronische Schaltung, Dichtmilch ohne Tubeless und Zahnriemen ohne Riemenantrieb
  werden **abgewählt, nicht gelöscht** — die Zeile bleibt im Stepper sichtbar und
  wieder ankreuzbar, falls die Erkennung danebenlag. Ohne `spec` greift die Prüfung
  gar nicht, im Zweifel gilt die KI-Auswahl. Die Antwort trägt zusätzlich
  `researched: bool`, damit die UI keine Recherche behaupten kann, die nicht
  stattgefunden hat.
  **Prompt-Konventionen** (`KudoPromptTests` sichert sie ab): `include` und `confidence`
  sind orthogonal und der Prompt sagt das ausdrücklich — `include` heißt „ist dieses Teil
  an diesem Rad verbaut", `confidence` heißt „wie sicher bin ich bei Marke/Modell". Ein
  Gravelbike hat immer eine Kette, auch wenn der Hersteller unbekannt ist; dann bleibt
  `brand` leer und `confidence` ist `low`, statt die Zeile ganz wegzulassen. Der
  Katalog-Block gibt `default_in_group` als `ueblich`/`Sonderfall` mit aus — das Frontend
  lässt `hint.include` genau diesen Default überschreiben, die KI darf ihn also nicht
  raten müssen. Lebensdauer-Overrides (`custom_warn_km` etc.) nur bei echter Abweichung,
  sonst gewinnt der gepflegte Katalogwert. Die IDs im Format-Beispiel sind bewusst
  **Platzhalter außerhalb des ID-Raums** (9001/9002/9003): vorher standen dort echte
  Katalog-IDs, die etwas anderes bedeuteten als das, wofür sie im Beispiel standen
  (Gruppe 1 = „Laufrad vorne" mit einer Kette darin, ein Verschleißteil unter
  `intervals`) — das Beispiel führte dem Modell also genau die Fehler vor, die
  `_clean_row()` hinterher wegwirft. Sichtbare Folge war, dass Kudo **gar keine
  Wartungsintervalle** lieferte: Verbrauchsmaterial kam als `part` zurück und fiel
  komplett aus dem Ergebnis.
  `api/ai_providers.py`: austauschbarer
  Gemini/Groq-Adapter (`AI_PROVIDER`-Setting) für die On-Demand-KI-Erklärung.
  `generate_json_researched()` ist `generate_json()` plus Google-Search-Grounding
  (`tools: [{google_search: {}}]`), gesteuert über `AI_GROUNDING_ENABLED` (Default
  **aus**). Zwei Eigenheiten, beide gemessen und bewusst: der Recherche-Aufruf setzt
  **kein** `responseMimeType` (ob JSON-Modus und Suchwerkzeug zusammen zulässig sind,
  ist nicht zugesichert — das JSON wird stattdessen im Prompt verlangt und mit dem
  Fence-Parser gelesen), und er **fällt bei Fehlschlag automatisch auf
  `generate_json()` zurück**. Letzteres ist kein theoretischer Fall: auf dem aktuellen
  Key liefert jeder grounded Aufruf HTTP 429 (`RESOURCE_EXHAUSTED`), während derselbe
  Aufruf ohne Werkzeug 200 gibt — nachgeprüft über `gemini-3.5-flash-lite`,
  `gemini-3.5-flash` und `gemini-flash-latest`. Grounding hängt an einem eigenen
  Kontingent; deshalb der Default aus, sonst zahlt man pro Aufruf einen vergeblichen
  Anlauf. `last_call_was_researched` sagt, ob wirklich recherchiert wurde.
  `generate_json()` erzwingt eine JSON-Antwort (Gemini `responseMimeType`, Groq
  `response_format`) mit deutlich höherem Token-Budget — die 300 Tokens der
  Freitext-Erklärungen reichen für ein komplettes Bike-Setup nicht. Bei
  `AI_PROVIDER=gemini` (Default) läuft intern ein `FallbackAIProvider`: primär das günstige
  Gemini-Flash-Lite-Modell (`GEMINI_MODEL`, Default `gemini-2.0-flash-lite`), bei Fehlschlag
  (fehlender Key/Timeout/Rate-Limit/...) automatisch Fallback auf Groq. `AI_PROVIDER=groq`
  nutzt direkt nur Groq, ohne Fallback-Kette. Die drei Endpoints unter `/api/maintenance/`
  (weather-explanation, check-instructions, condition-report — NICHT die Fahrt-Zusammenfassung
  in `app_dashboard`) rufen statt `get_ai_provider().generate_text()` direkt
  `ai_providers.py::generate_reviewed_text()` auf: lässt die generierte Antwort zusätzlich vom
  jeweils anderen Gemini/Groq-Modell auf Sinnhaftigkeit/Konsistenz mit den Ausgangsdaten
  gegenprüfen (fail-open, falls das Gegenstück-Modell keinen Key hat oder die Prüf-Anfrage
  selbst fehlschlägt), bei durchgefallener Prüfung genau eine Neugenerierung, danach wird
  ungeprüft ausgeliefert statt ein zweites Mal zu prüfen. Zweite KI-Erklärung analog dazu:
  `bikes/<id>/condition-report/` fasst `compute_wear()` über alle aktuell montierten
  Komponenten eines Bikes zusammen (statt nur eine Komponente/nur die Wetter-Achse);
  Cache-Felder `Bike.condition_report`/`condition_report_generated_at`, Staleness über
  `services.py::bike_condition_report_is_stale()` (Max über letzten Ride-Import,
  `weather_wear_computed_at` der montierten Komponenten, letzten `ComponentCheck`).
  Dritte KI-Erklärung: `components/<id>/check-instructions/` liefert eine praktische
  Schritt-für-Schritt-Anleitung, wie der Nutzer die Komponente selbst prüfen kann
  (`services.py::build_check_instructions_prompt`) — bekommt `compute_wear()`s
  `warn_status_overall` nur als Dringlichkeits-Kontext, berechnet sonst nichts selbst.
  Cache-Felder `Component.check_instructions`/`check_instructions_status`/
  `check_instructions_generated_at`; Staleness simpler als bei den anderen beiden KI-Endpoints
  (kein Zahlen-Vergleich nötig) — ungültig sobald sich `warn_status_overall` seit der letzten
  Generierung geändert hat (typischerweise nach einer Freigabe via `ComponentCheckView`).
  Management-Command `recompute_weather_wear.py` (Backfill, `--dry-run`).
  **Eigene Lebensdauer** (`api/life.py`, `GET components/<id>/life-estimate/`): Vorschlag aus den
  Prüfungen desselben Fahrers an Teilen derselben Vorlage, ab zwei Messungen und 15 % Abweichung;
  übernommen per PATCH als `custom_warn_km`.
  **Kalibrierung** (`api/calibration.py`, `manage.py calibrate_wear [--category] [--dry-run]`):
  schätzt das Regengewicht von Antrieb/Bremsen zusammen mit dem Tempo jedes Teils — getrennt
  hielte sie einen kräftigen Fahrer für schlechtes Wetter. Hitze/Kälte/Wind bleiben Startwerte.
  Nur Nutzer mit `Profile.calibration_consent_at`, **nie Teile mit Strava-Fahrten**, nur bekannte
  Vorgeschichte und ≥ 95 % der km mit Wetter. Ein Lauf ändert nichts, er speichert einen
  `CalibrationRun` (nur Summen); zum Vorschlag wird er erst ab 300 Teilen/100 Nutzern, kleiner
  Unsicherheit und besserer Vorhersage bei ungesehenen Nutzern, höchstens ±0,2 je Lauf.
  **Freigeben/Zurücknehmen nur als Admin-Aktion**; danach rechnet `recompute_after_calibration`
  alle Räder neu, dadurch umgesprungene Ampeln gelten als gemeldet (sonst eine Mail-Welle).
  Danach `wear-formula.ts` im Frontend nachziehen.
  **`api/lifecycle.py` ist die einzige Stelle für Zustandswechsel** von Teilen und
  Baugruppen: aufziehen, abnehmen, ausmustern, wiederherstellen, umziehen, Laufrad
  wechseln. Die Views rufen nur diese Funktionen auf; sie halten die Nutzungszeiträume
  richtig und rechnen danach den Wetter-Verschleiß der betroffenen Teile nach (ein
  Fehler dabei lässt den Wechsel nie scheitern). Alle nehmen optional ein Datum
  (`on`): Zukunft → 400 `future_date`, eine Geschichte, die nicht aufgeht (Tausch vor
  dem Einbau, Wechsel vor dem letzten Einsatz), → 400 `date_before_mount` statt stiller
  Korrektur.
  *Einzelne Teile* (`components/<id>/mount|unmount|retire|restore|undo-replace|move/`):
  `mount_component()` zieht ein Teil auf und legt das bisherige ins Regal — ab da zählen
  die km für das neue, das alte bleibt bei seiner Zahl stehen, und beim
  Hin-und-Herwechseln zweier Beläge zählt jeder nur seine eigenen km.
  `unmount_component()` → `spare`, `retire_component()` → `retired` (und löst seine
  Kopplungen, sonst kehrte es beim nächsten Laufradwechsel zurück), `restore_component()`
  → zurück ins Regal. `undo_replace(new, old, linked_to)` nimmt „Ersetzen“ zurück: löscht das neue Teil und lässt den
  letzten Zeitraum des alten weiterlaufen (kein zweiter, sonst fehlten beim Rückdatieren Fahrten); die
  beim Ausmustern gelösten Kopplungen schickt der Client als `linked_assembly_ids` mit (400
  `not_replaced`, wenn das neue nicht mehr sitzt). `move_component()` zieht ein Teil auf einen Platz **gleicher Art
  am selben Rad** um (der Reifen vom Alu- aufs Carbon-Laufrad) und nimmt seine km mit,
  weil sie an seinen Zeiträumen hängen, nicht am Slot (400 `slot_mismatch` sonst).
  `add_component(slot, mount=...)` (`POST slots/<id>/components/`) legt ein neues Teil
  an, mit `mount=False` direkt ins Regal (der Winterreifen für November). Auf einer
  ausgemusterten Baugruppe geht nichts davon (400 `assembly_retired`).
  `set_installed_on()` korrigiert den ersten Einbautag — die km ab dann zählen — und
  zieht dabei den Beginn der Baugruppe mit zurück (`pull_first_period_back()`); eine Zeit
  im Keller dazwischen fällt per `intersect_windows()` heraus. Ohne das zeigte der
  naheliegende Ablauf „Baugruppe heute anlegen, dann die Teile aufs echte Datum
  setzen" 0 km. Nach vorne geschoben wird nie. Saß in der Zeit ein Vorgänger im selben
  Platz, endet er am neuen Einbautag (`_make_room()`), geht das nicht auf → 400
  `date_before_mount`; sonst zählte jede Fahrt für beide Teile. **`POST bikes/<id>/installed-at/`**
  (`set_installed_on_bulk()`) setzt das für alle montierten Teile auf einmal, optional
  auf eine Baugruppe begrenzt; ohne Begrenzung nur, was am Rad ist — ein geparkter Satz
  hat seine eigene Geschichte. `set_prior_km()` gibt der Wetter-Achse dieselbe
  Vorgeschichte (über deren Wetter wissen wir nichts).
  *Baugruppen:* `activate_assembly()` (`POST assemblies/<id>/activate/`) zieht eine
  geparkte Baugruppe auf: was an ihr gekoppelt ist, wechselt mit (das andere Laufrad des
  Satzes, die passenden Beläge — **nicht die Bremse**), der bisher aufgezogene Satz wird
  geparkt und behält seine Teile, alles zum selben Zeitpunkt. Wird dabei ein Belag
  abgenommen, merkt sich das abgezogene Laufrad ihn als Partner, falls es keinen hat —
  die Kopplung einmal einzurichten reicht, der Rückweg stimmt von selbst.
  `GET activate/` liefert die Vorschau aus **derselben** Rechnung (`plan_activation()`),
  inklusive Teilen, die mangels Partner montiert bleiben (`unpaired`). Ausgemustertes
  lässt sich nicht aufziehen (400 `retired`). `retire_assembly(with_linked=...)`
  (`POST assemblies/<id>/retire/`) mustert aus: montierte Teile mit, Ersatzteile bleiben
  Ersatz; erneutes Ausmustern ändert nichts. `restore_assembly()`
  (`POST assemblies/<id>/restore/`) holt sie samt der am selben Tag mit ausgemusterten
  Teile zurück — geparkt, wenn schon etwas aufgezogen ist, und ein am selben Tag
  ausgemusterter gekoppelter Partner kommt mit. Ein „Baugruppe erneuern" (`swap/`) gibt es
  nicht mehr: es hinterließ montierte Teile an ausgemusterten Baugruppen (in `0025`
  bereinigt); erneuert wird je Teil.
  **Baugruppen-Endpoints** (`api/views.py`): `GET groups/?bike_type=` liefert den
  `ComponentGroup`-Katalog mit genesteten Templates (getrennt `parts`/`consumables`).
  `GET bikes/<id>/assemblies/` liefert in einem Rutsch die aktiven Baugruppen (Slots inkl.
  Wear + Intervalle inkl. Status), die geparkten (`parked_assemblies`), die ausgemusterten
  (`retired_assemblies`), die ungruppierten Alt-Slots (`ungrouped_slots`), die Teile im
  Regal (`spare_components`) und die anlegbaren Katalog-Gruppen (`available_groups`). Dort
  fehlt ein Bereich mit vorhandener Instanz (man ergänzt Teile statt eine zweite Bremse
  anzulegen); ein Laufrad bleibt dagegen wählbar und trägt `has_active_instance` — bis
  Anfang September 2026 wurden auch Laufräder herausgefiltert, und ein zweiter
  Laufradsatz ließ sich im Dialog schlicht nicht anlegen.
  `POST bikes/<id>/assemblies/` legt eine Baugruppe komplett an (ein Dialog = eine
  Baugruppe): `BikeAssembly` + Slots + Teile für die inkludierten `parts` +
  `MaintenanceInterval`s für die inkludierten `intervals`, atomar, über `lifecycle`.
  Templates werden serverseitig gegen `group.templates` geprüft, Bike-Typ-Mismatch → 400.
  Ist für ein Laufrad **bereits eine Instanz aufgezogen, entsteht die neue geparkt** —
  die bestehende soll nicht ungefragt verdrängt werden, ihre Teile sammeln bis zum
  Aufziehen keine km; `activate: true` erzwingt den direkten Wechsel. Ein Part-Item kann
  statt `brand`/`model_name` eines von zwei Übernahme-Feldern mitgeben (gegenseitig
  ausschließend, keines legt eine neue `Component` an): `existing_slot_id` hängt einen
  ungruppierten Slot samt montiertem Teil in die Baugruppe um und zieht ihren Beginn auf
  dessen ersten Zeitraum zurück; `reuse_component_id` holt ein Teil aus dem Regal per
  `move_component()` auf einen neuen Platz. In beiden Fällen bleibt die Geschichte des
  Teils stehen, denn sie hängt an seinen Zeiträumen — eine eingefrorene Zahl
  (`carried_over_*`) braucht es dafür nicht mehr. `SpareComponentSerializer.prior_wear_km`
  zeigt die bisherigen km schon im Vorschlag. `_spare_components_for_bike` liefert
  bewusst **alle** Regal-Teile je Template, ohne auf einen Kandidaten zu reduzieren — keine
  Datums-Heuristik („zuletzt ausgebaut"/„am längsten montiert") erriet zuverlässig den
  richtigen, mal gewann ein Test-Artefakt, mal ein uralter Platzhalter. Der Client
  (`AssemblyChecklistComponent`) zeigt bei mehreren eine Auswahl. `_validate_assembly_items`
  prüft, dass Slot/Teil zum Bike und zum Template der Zeile gehören (bei
  `existing_slot_id` zusätzlich: ungruppiert und mit montiertem Teil).
  **`DELETE assemblies/<id>/?confirm=true` löscht endgültig**, samt aller Teile und ihres
  Verlaufs — wer die Geschichte behalten will, mustert aus. Ohne Bestätigung 400
  `confirm_required` mit der Zahl der Teile (eine leere Baugruppe braucht keine). Vorher löste DELETE nur die Gruppierung auf und hängte dabei
  die Teile eines Laufrads aus dem Keller als „am Rad" zurück. Analog
  `DELETE slots/<id>/?confirm=true`.
  **`POST assemblies/<id>/items/`** trägt ein einzelnes Element in eine bestehende
  Baugruppe nach (der Assistent greift nur beim Anlegen). `template.maintenance_kind`
  entscheidet, ob ein Slot oder ein `MaintenanceInterval` entsteht; Template muss zur
  Gruppe gehören, Duplikat → 400.
  `POST bikes/<id>/slots/` gibt es nicht — Slots entstehen über den Baugruppen-Create oder
  `items/`; `GET` bleibt. Eigene Vorlagen (`POST templates/`) gehören ihrem Anleger und
  sind nur für ihn sichtbar/änderbar, gelöscht nur wenn unbenutzt; Katalog-Vorlagen sind
  read-only (vorher lagen eigene Vorlagen besitzerlos in einem gemeinsamen Topf).
  `POST intervals/<id>/log/` = "Erledigt". Katalog + Zuordnung aller System-Templates zu
  Gruppen in Migration `0016`, Backfill bestehender Slots → `BikeAssembly`/
  `MaintenanceInterval` in `0017`. Kassette gehört seit Migration `0020` zur Gruppe
  "Laufrad hinten" (nicht mehr "Antrieb") — sie sitzt auf dem Freilaufkörper und wechselt
  beim Laufradwechsel mit. `0020` hängt dafür auch bestehende Kassette-Slots in den
  aktiven "Laufrad hinten"-Satz desselben Bikes um; ohne aktiven Satz bleibt der Slot
  ungruppiert.
  **`api/history.py` ist die einzige Quelle für den Verlauf eines Rads**
  (`GET bikes/<id>/history/` → `{"events": [...]}`, neueste zuerst, Zahl der
  Queries unabhängig von der Menge). Gebaut aus dem, was ohnehin gespeichert ist — ein eigenes
  Ereignis-Log gibt es nicht: Einbau/Ausmustern aus `Component.installed_at`/`retired_at`,
  jede `ComponentCheck`, jedes `MaintenanceLog`, Auf-/Abziehen aus den
  `AssemblyUsagePeriod`s **nur bei `kind=assembly`** (Laufradsätze), Ausmustern einer
  Baugruppe. **Bewusst nicht** aus den `ComponentUsagePeriod`s: die enden und beginnen bei
  jedem Laufradwechsel neu, als „ein-/ausgebaut" stünden dann Ereignisse da, die nie
  passiert sind. Das Ende einer Periode am Ausmusterungstag steht nur als „ausgemustert".
  Die Einträge sind Daten (`kind`, `title`, `part`, `product`, `where`, `condition_pct`, `km`,
  `note`), keine Sätze. **Ein Tausch ist ein Eintrag**: ausgemustert und eingebaut am selben Tag im
  selben Platz steht als `installed` mit `replaces` (`label`, `km` samt Vor-km, `previous_km` des
  Teils davor), damit ein älterer Client ihn weiter versteht;
  formuliert wird im Client (`shared/utils/history.ts`).
  Jeder Eintrag trägt `on_time`: entstand er binnen `ON_TIME_DAYS` oder erst später? (`created_at`
  gegen das Datum, None wenn es sich nicht sagen lässt.)
  **Rad-Pass** (`BikePass`, `api/bike_pass.py`, `api/pass_views.py`): die Geschichte eines Rads
  als Seite für Käufer, `GET pass/<token>/` ohne Konto, gedrosselt, `noindex`. Er sagt nichts
  über den Menschen (keine Notizen, Fahrten, Zeiten; Rahmennummer nur die letzten vier
  Zeichen) und **nichts aus Strava**: km und Ampel eines Teils stehen nur da, wenn in seinen
  Zeiten am Rad keine Strava-Fahrt liegt (`partner_policy.OwnRides`). Die
  Überschrift ist immer `Bike.name`, auch bei einem Strava-Rad: der Besitzer sieht ihn vor dem
  Veröffentlichen im Formular und gibt ihn damit selbst an. PATCH `title` benennt das Rad um,
  `BikePass.title` wird nicht mehr gelesen. Unbekannt ist immer
  `None`, nie 0. Neue Felder auf dem Pass brauchen beide Prüfungen. Verkäufer-Endpoints:
  `bikes/<id>/pass/` (GET legt nichts an, PATCH), `…/pass/link/`, `…/pass/handover/`.
  **Übergabe** (`api/handover.py`, `POST pass/<token>/claim/ {secret}`): der Link allein genügt
  nicht, der Schlüssel gilt 7 Tage und einmal. Der Käufer bekommt eine **Kopie** samt Verlauf,
  die Fahrten bleiben beim Verkäufer, ihre km stecken als Übertrag in den Teilen (wie beim
  Trennen von Strava). Teile und Intervalle mit Strava-Fahrten kommen ohne km an:
  `km_gap_at` heißt „bis hierhin unbekannt", `compute_wear` und `MaintenanceInterval.status`
  sagen dann `unknown` statt grün, bis nach der Übernahme einmal geprüft bzw. erledigt wurde
  (`km_gap` in der API). Wer ein Feld an Teil, Prüfung oder Intervall ergänzt, entscheidet
  hier, ob es mitgeht. `Bike.handovers` merkt die Tage der Besitzerwechsel.
  **`api/year_stats.py`** liefert die Jahresbilanz für den Showroom
  (`GET bikes/<id>/stats/?year=`, ohne `year` das laufende, Zukunft/Unsinn → 400
  `invalid_year`): km, Fahrten, nasse Fahrten (`WET_MM_PER_HOUR`, Kopie des Frontend-Werts
  in `ride-insights.ts`) und je `ComponentCategory` der **heute montierten** Teile der
  Wetteraufschlag des Jahres, aufgeteilt auf Regen/Kälte/Hitze/Wind. Dieselbe Formel wie
  `WeatherWearService`; die Treiber verteilen den gekappten Aufschlag im Verhältnis der
  ungekappten Beiträge, ihre Summe ist also genau `extra_km`. Bewusst **keine Summe über
  Kategorien** — jede zahlt ihren eigenen Multiplikator, die Summe hätte kein Teil je
  gesehen. Jahresgrenzen als „UTC" gelesen, weil `start_date` Ortszeit mit `Z` ist.
  Drei Queries, unabhängig von der Zahl der Fahrten.
  Endpoints unter `/api/maintenance/`: `assistant/models/`,
  `bikes/<id>/assistant/setup/`, `bikes/`, `bikes/<id>/condition-report/`,
  `bikes/<id>/next-ride/`, `bikes/<id>/history/`, `bikes/<id>/stats/`,
  `bikes/<id>/installed-at/`, `groups/`, `bikes/<id>/assemblies/` (GET/POST),
  `assemblies/<id>/` (GET/PATCH/DELETE), `assemblies/<id>/items/`,
  `assemblies/<id>/activate/` (GET = Vorschau, POST), `assemblies/<id>/retire/`,
  `assemblies/<id>/restore/`, `assemblies/<id>/links/` (PUT), `bikes/<id>/intervals/`,
  `intervals/<id>/` (PATCH/DELETE), `intervals/<id>/log/` (POST/DELETE),
  `bikes/<id>/slots/` (nur GET), `slots/<id>/` (GET/PATCH/DELETE),
  `slots/<id>/components/` (GET/POST), `components/<id>/` (GET/PATCH/DELETE),
  `components/<id>/mount|unmount|retire|restore|undo-replace|move/`, `components/<id>/check/`
  (POST/DELETE), `components/<id>/weather-explanation/`,
  `components/<id>/check-instructions/`, `components/<id>/life-estimate/`, `templates/`,
  `templates/<id>/`.
- **`app_notifications`** — E-Mail-Versand, kein eigenes Domain-Model (keine Endpoints, kein
  `urls.py`). Dedupe-/Status-Felder für Benachrichtigungen liegen stattdessen direkt an den
  betroffenen Domain-Models (analog zu den KI-Cache-Feldern in `app_maintenance`):
  `Profile.email_notifications_enabled`/`welcome_email_sent_at`,
  `Component.last_warn_notified_status`, `MaintenanceInterval.last_warn_notified_status`
  (von „Erledigt“ geleert), `Bike.predicted_unsafe_notified_for_date`.
  `services.py::send_templated_email()` rendert ein gemeinsames HTML-Template
  (`templates/emails/base_email.html`, alle E-Mails erben per `{% extends %}` davon) mit
  Plaintext-Fallback via `html_to_plaintext()`. Letzteres statt `strip_tags` allein, weil
  `strip_tags` nur Tags entfernt, nicht den Inhalt von `<style>` — sonst landet das
  komplette Stylesheet im Plaintext-Teil; zusätzlich werden HTML-Entities aufgelöst.
  Das Layout ist ein **Werkstattzettel** und **tabellenbasiert** (Outlook rendert mit
  Word und bricht bei div/flex): helles „Zeichenpapier" mit den Light-Mode-Tokens der
  App, dunkles Band mit der Wortmarke, Lime nur auf dem Knopf — durchgehend dunkel wie
  die App invertieren Outlook und einige Gmail-Dark-Modes teilweise. **Keine Webfonts
  per `<link>`**: Google Fonts schickt beim Öffnen die IP des Empfängers an Google; es
  zählen die Fallback-Stacks. Je Teil eine Zeile (`templates/emails/_wear_line.html`):
  Statusform (◆/▲), die Zahl, nach der man handelt („312 km drüber"/„noch 18 Tage"),
  Herleitung und ein Balken. **Die Templates rechnen nichts** — `presentation.py` baut
  aus `compute_wear()` die `WearLine`s, gruppiert je Rad, formuliert Betreff
  (nennt das dringendste Teil) und Überschrift, in Sprache und Einheiten des Empfängers
  (`core/region.py`). Die
  Zahl kommt aus `wear_basis` (`compute_wear()`), aus dem auch `partRemaining()` im Frontend
  liest; nur die Formulierung steht an beiden Stellen. Design prüfen ohne Versand:
  `python manage.py preview_emails --text --open` (schickt die Beispieldaten durch
  dieselben Helfer und gibt den Betreff mit aus). `send_templated_email()` gibt bei
  Opt-out/fehlender E-Mail/Versandfehler `False` zurück statt zu werfen. Die Willkommens-Mail
  (`send_welcome_email_task`) geht automatisch bei Erstanmeldung (Hook in
  `app_auth/api/views.py::StravaAuthCallbackView`), rückwirkend für Bestandsnutzer per
  Admin-Action "Willkommens-E-Mail senden" auf `ProfileAdmin`.
  **Höchstens eine Nachricht am Tag** (`daily.py`, Stand je Profil in `NoticeState`), über alle
  Anlässe und Wege zusammen: (1) Fahrtipp, (2) Komponenten-Warnung
  (warn/critical, gebündelt als eine Sammel-Mail statt einer Mail pro Komponente;
  **Pflege-Intervalle gehören mit hinein** — `services.interval_due()` →
  `presentation.interval_line()`, bis Dezember 2026 fehlten sie und „Kette ölen“ meldete
  sich nie) — zwei Auslöser teilen sich denselben Dedupe (`last_warn_notified_status`
  an Teil bzw. Intervall): sofort nach
  einer Fahrt (`check_component_warnings_for_bike` → `after_ride_notice()`, siehe Hook in
  `app_maintenance`) und am nächsten Morgen, wenn der Tag schon eine Nachricht hatte oder etwas
  allein durch die Zeit fällig wird; (3) Fahrt-Vorhersage (Pro) — sagt aus dem Ride-Verlauf eines Bikes (Median
  der Tage-Lücken zwischen den letzten Fahrten, siehe
  `app_dashboard/api/services.py::ride_rhythm`, die einzige Quelle für Fahrtrhythmus und
  -strecke; `predict_next_ride_date`/`_km` sind dünne Wrapper) das nächste voraussichtliche
  Fahrtdatum voraus und warnt, wenn eine Komponente bis dahin voraussichtlich kritisch wird
  (`compute_wear(..., as_of=predicted_date)`), obwohl sie **heute** noch nicht kritisch ist —
  ist sie das schon, deckt (2) den Fall bereits ab, keine doppelte Mail. **Das gilt je
  Teil, nicht je Rad**: früher fiel das ganze Rad heraus, sobald irgendein Teil kritisch
  war, und ein liegengelassenes Teil schaltete die Vorhersage dauerhaft ab. Intervalle
  werden genauso projiziert. Dedupe über das **ungeklemmte** Datum (`next_ride_raw`): in einer
  Pause ist das vorhergesagte Datum immer „heute“, die Mail käme sonst täglich. Warum ein Rad keine Mail bekommt, zeigt
  `python manage.py notification_diagnose [--profile ID]` (verschickt nichts, keine
  Adressen im Output), auf dem Server per Workflow `notification_diagnose.yml` samt
  Supervisor-Status von Worker und Beat.
  **Der Morgen** (`send_morning_notices`, Beat jede Stunde → `run_morning()`) nimmt die Profile,
  bei denen es gerade 7 Uhr ist (`Profile.timezone`, meldet die App; am Wochenende 8), und holt
  bis zu vier Stunden nach. Was zusammenkommt, steht in einer Nachricht. Erst wird der Tag
  belegt (`NoticeState.claim()`), dann verschickt, dann gilt es als gemeldet; scheitert der
  Versand, gibt `release()` den Tag wieder frei.
  **Weg:** an die angemeldeten Geräte (`web_push.py`), sonst als Mail. Nach einer Fahrt klingelt
  ein Gerät nur zwischen 7 und 21 Uhr Ortszeit. Der Fahrtipp geht nie als Mail.
  **Fahrtipp** (`ride_tip.py`, Schalter `ride_tips_enabled`): nur bei gutem Fenster aus
  `app_dashboard/api/ride_window.py`, nur wenn der Nutzer nach seinem Abstand wieder dran ist
  oder danach nichts Gutes kommt, nach 30 Tagen Pause gar nicht, nach einem Hinweis ohne Fahrt
  drei Tage Ruhe.
  **Web Push** (`GET|POST|DELETE /api/notifications/push/`): eigene Umsetzung von RFC 8291/8292
  mit `cryptography`, geprüft am Beispiel aus dem RFC. Der Server-Schlüssel (`PushKey`) entsteht
  beim ersten Gebrauch und liegt mit `FIELD_ENCRYPTION_KEYS` verschlüsselt in der Datenbank,
  einzurichten ist nichts. Der Endpoint kommt vom Nutzer, deshalb nur die Dienste der
  Browserhersteller (`is_push_service()`, sonst SSRF) und keine Weiterleitungen. 404/410 löscht
  das Gerät. Endpoint und Inhalt nie loggen. Die Store-Apps können das nicht, dafür braucht es
  FCM und APNs. `tasks.py` liegt
  bewusst auf oberster Ebene statt unter `api/` (siehe Celery-Autodiscover-Hinweis unten).
- **`app_strava_webhook`** — Strava-Push-Webhook, Endpoint **außerhalb** von `/api/`:
  `/strava/webhook/`. `GET` = Subscription-Challenge, `POST` → Celery-Task
  `process_strava_webhook`: `delete` → `forget_strava_activity()`, `create` importiert via
  `StravaImportService`. **Der Webhook ist nicht signiert**, jeder kann ihn aufrufen: vor
  Löschen und Trennen fragt `_strava_refuses()` deshalb bei Strava nach (Aktivität 401/404
  bzw. `/athlete` 401). Netzfehler, 429 und 5xx → später erneut statt löschen. Management-Command `resync_strava_activities.py` für manuelles
  Re-Enqueue fehlgeschlagener Imports.
- **`app_radcomputer`** — Backend für den Radcomputer im Frontend (Fahrt aufzeichnen am
  Lenker). **Aufgezeichnete Fahrten gehen nicht hier durch**, sondern an
  `POST /api/activities/import/` (`source=recorder`, siehe `app_dashboard`); die früheren
  `upload/`, `upload/<id>/` und `activities/<id>/complete/` sind entfallen. Hier bleiben:
  `GET routes/` → gespeicherte Routen des Athleten (Radrouten zuerst, IDs als String, weil
  länger als JS-Zahlen, `polyline` = Stravas `summary_polyline` für den Umriss in der Liste,
  leer ohne Kartendaten), `GET routes/<id>/gpx/` → GPX (ohne Strava 403
  `strava_not_connected`). Der Upload zu Strava braucht `activity:write`; der Login fragt es
  mit an, Strava lässt es aber abwählen — fehlt es in `StravaConnection.scope`, meldet der
  Import `strava_upload.status = scope_missing` und das Frontend holt die Erlaubnis nach.
  **Ohne Konto:** nur `wind/` antwortet auch Gästen, mit `consent=1` (die Einwilligung steht auf
  dem Gerät) und gedrosselt (`guest_wind`); mit Konto zählt allein die im Konto.
  `GET wind/?lat=&lon=` liefert den **aktuellen** Wind am Standort (Open-Meteo-Forecast,
  `speed_kmh`/`gusts_kmh`/`direction_deg` meteorologisch = woher, wie `api/wind.py`), aus
  demselben Abruf außerdem `temperature_c` und `precipitation_mm` (Summe der letzten
  15 Minuten) für die Datenfelder „Temperatur“ und „Regen jetzt“. Live-
  Koordinaten an einen Dritten → nur mit Wetter-Einwilligung (403
  `weather_consent_required`, nichts verlässt den Server). Koordinaten werden auf 2
  Nachkommastellen (~1 km) gerundet, bevor sie rausgehen; das ist zugleich der
  Cache-Schlüssel (10 min, Djangos Default-Cache). Open-Meteo-Ausfall → 502, wird nicht
  gecacht. Koordinaten nie loggen. Der Radcomputer fragt alle 10 min bzw. 5 km neu.
  **Standort teilen** (`LiveShare`, `live.py`, `live_views.py`, Aufräumen `tasks.py`): die laufende
  Fahrt für jeden mit dem Link. `GET|PUT|DELETE live/` (Link anlegen, ändern, beenden),
  `POST live/position/` (Lenker, alle 15 s, antwortet mit `have` = so viele Punkte sind hier, 410
  `live_share_gone`, sobald nicht mehr geteilt wird), öffentlich `GET /api/live/<token>/` (ohne
  Konto, ohne Cookie, `noindex`, liefert nur, was die Seite noch nicht hat). Das Heikelste, was die App
  kennt, deshalb: Spur, Position und Route liegen **nur verschlüsselt** (`crypto.py`), werden mit dem
  Ende der Fahrt gelöscht und sonst stündlich, `KEEP_HOURS` nach der letzten Nachricht. Die Umgebung
  des Starts und Routen aus Strava schickt der Client gar nicht erst mit. Der Datenexport nennt nur
  Name und Dauer. Nie loggen, auch nicht im Fehlerfall.
  Dazu drei weitere Models, alle per CASCADE am `Profile` (Kontolöschung räumt sie mit
  ab): `RadcomputerSettings` (1:1, explizite Felder mit Choices/Bereichen statt JSON —
  einzige Ausnahme `data_pages`, die frei belegten Datenseiten als
  `[{name, fields: [...]}]`: Seitenzahl und Felder sind frei, der Serializer prüft nur
  Form und Schlüsselformat, nicht die Feldnamen, damit ein neues Client-Feld keine
  Backend-Änderung braucht; dazu `map_style` (Vorgabe `kudos` = die eigene Karte des Clients), `bell_button` und `bell_sound` (Klang der Klingel, Schlüssel wie
  `BELL_SOUNDS` im Frontend); `aero_positions` =
  Sitzpositionen der Positionstaste, höchstens vier aus `aero.POSITION_NAMES`, Namen frei,
  die erste ist die Grundposition;
  `GET|PUT settings/`, `PUT` ist ein partielles Upsert, `GET` liefert ohne Datensatz die
  Defaults mit `stored: false`) und `SavedPlace` (feste Ziele, `GET|POST places/`,
  `DELETE places/<id>/`, max. 50, `POST` mit vorhandenem Namen ersetzt). **Name und
  Koordinaten stehen nur verschlüsselt in `SavedPlace.ciphertext`** (`crypto.py`, Fernet,
  Schlüssel `FIELD_ENCRYPTION_KEYS`) — ein Ort „Zuhause" ist die Wohnadresse. Deshalb
  kein Unique-Constraint/keine Suche auf dem Namen (bräuchte Klartext), die
  Eindeutigkeit stellt die View her; `__str__` und Logs nennen nur die Id, nicht
  entschlüsselbare Einträge werden übersprungen und geloggt statt die Liste zu sprengen.
  Kein Admin für beide.
  Dazu `SavedWorkout` (geladene Trainingsdateien, `GET|POST workouts/`, `DELETE workouts/<id>/`,
  max. 50, nur `.zwo`/`.erg`/`.mrc` bis 100.000 Zeichen, gleicher Dateiname ersetzt): der
  Inhalt liegt unverändert da, gelesen wird er nur im Client. `RadcomputerSettings.trainer_mount` =
  Aufbau der Rolle, Vorgabe für `Ride.indoor`.
- **`app_wahoo`** — Wahoo Cloud API (Einrichtung: `docs/einrichtung/wahoo.md` im Frontend). Ohne
  `WAHOO_CLIENT_ID`/`_SECRET`/`_WEBHOOK_TOKEN` antwortet `GET /api/wahoo/` mit `available: false`, und die
  App zeigt nichts davon. Immer frei, nie Pro: das Agreement (§7) verbietet, dafür Geld zu nehmen.
  **Tokens** liegen verschlüsselt (`FIELD_ENCRYPTION_KEYS`), erneuert wird nur in `client.access_token()`
  unter Zeilensperre: Wahoo wechselt beide Tokens, und mit der ersten Anfrage verfällt das alte Paar.
  Lehnt Wahoo ab, steht `needs_reconnect`, und niemand fragt dort weiter.
  **Neue Fahrten** meldet der Webhook. Er ist nicht signiert, deshalb zählen daraus nur die Ids; das
  Training holt `import_wahoo_workout` mit dem Token des Nutzers (`importer.py`: FIT-Datei, sonst die
  Zahlen der Zusammenfassung; `external_id` aus der Id des Trainings). **Alte Fahrten** (`history.py`)
  gehen seitenweise durch, jede Seite ein Auftrag. Wahoo zählt Anfragen **je App**, nicht je Nutzer
  (freigegeben 5.000 am Tag): ist es voll, steht in `history_resume_at`, wann es weitergeht.
  **Trennen** (`DELETE /api/wahoo/?rides=keep|delete`): der Nutzer entscheidet, ob die Fahrten bleiben
  (§8 des Agreements erlaubt das Behalten nur mit seiner Zustimmung); beim Löschen bleibt der
  Verschleiß stehen. Was er einzeln löscht, merkt sich `deleted_rides`, sonst käme es mit den alten
  Fahrten zurück. Zu Strava schickt Kudos Care Wahoo-Fahrten nie (400 `wahoo_ride`).
- **`app_billing`** — Kudos Pro (Plan: `kudos_care_frontend/docs/plaene/monetarisierung.md`).
  `Entitlement` je Profil: `source` (`web`|`apple`|`google`|`grant`), `status`,
  `expires_at` (leer = unbefristet), `external_id` (Paddle `sub_…`, eindeutig je Quelle),
  Kündigungs-/Zahlungs-Links. **`entitlements.py::has_pro(profile)` ist die einzige Frage**,
  die der Rest stellt; `HasPro` als DRF-Permission, `pro_required_response()` (403
  `pro_required`). **Solange `BILLING_ENFORCED` aus ist, hat jeder Pro** — die Sperren sind
  gebaut, greifen aber erst mit dem Verkaufsstart. Gilt `canceled`, solange `expires_at` in
  der Zukunft liegt (gekündigt = läuft zum Periodenende aus); `paused` zählt nicht.
  **Gesetzt wird ein Entitlement nur serverseitig**: per Webhook der Kasse oder im Admin
  (Geschenke), nie vom Client. Web-Kasse ist **Paddle** (Merchant of Record):
  `POST /api/billing/paddle/webhook/` prüft die HMAC-Signatur (`Paddle-Signature`, höchstens
  5 min alt), ohne `PADDLE_WEBHOOK_SECRET` wird alles abgelehnt; `paddle.py::
  apply_subscription_event()` überträgt `subscription.*`, das Profil kommt aus
  `custom_data.profile_id`, ältere Ereignisse überschreiben keine neueren
  (`last_event_at`), offene Zahlung behält 7 Tage Pro. `GET /api/billing/status/` liefert
  Status und Checkout-Konfiguration (öffentlicher Client-Token, Preis-Ids). Die
  **Kontolöschung kündigt vorher laufende Web-Abos** (`cancel_web_subscriptions()`); klappt
  das nicht → 502 `subscription_cancel_failed` und das Konto bleibt, statt ein zahlendes Abo
  zu verwaisen. `manage.py grant_pro --existing [--days 365]` schenkt allen Bestandsprofilen
  Pro — **zum Verkaufsstart** ausführen, nicht beim Deploy, damit das Jahr ab dann zählt;
  wiederholbar, `--profile ID` für Einzelne. Einrichtung: `kudos_care_frontend/docs/einrichtung/pro-paddle.md`.
  **Was Pro ist** (`HasPro` an der View): `activities/<id>/summary|wear-impact|aero/`,
  `activities/aero-history/`, `ride-window/`, `notifications/push/`, `bikes/<id>/next-ride|stats|condition-report/`,
  `components/<id>/weather-explanation|check-instructions/`, `assemblies/<id>/links/`,
  ein **zweiter** Laufradsatz derselben Gruppe (im Create, Wechseln zwischen vorhandenen
  bleibt frei, sonst säße nach dem Abo-Ende ein Satz fest) und die Vorhersage in der
  Nachricht am Morgen. **Nie Pro:** Strava-Funktionen (Policy §5.8),
  Warn-Mails, Ampel, Datenexport, Kontolöschung. `me/` liefert `pro`, der Export die
  Entitlements.
- **`core`** — Projekt-Config: `settings.py`, `urls.py`, `celery.py`.

## URL-Struktur (`core/urls.py`)

```
""              -> app_strava_webhook   (/strava/webhook/, NICHT unter /api/)
"admin/"        -> Django Admin
"api/"          -> app_auth             (/api/strava/auth|me|logout/)
"api/"          -> app_dashboard        (/api/strava/sync*, /api/activities/*)
"api/"          -> app_maintenance      (/api/maintenance/*)
"api/radcomputer/" -> app_radcomputer  (/api/radcomputer/upload|activities|routes|wind|settings|places|live/*)
"api/live/<token>/" -> app_radcomputer  (geteilte Fahrt, ohne Konto)
"api/wahoo/"    -> app_wahoo        (Stand, authorize/, connect/, history/, webhook/)
"api/billing/"  -> app_billing      (/api/billing/status/, /api/billing/paddle/webhook/)
```

## Auth-Flow

Django Built-in `User` (kein `AUTH_USER_MODEL`-Override), 1:1 verknüpft mit `Profile`,
optional daran eine `StravaConnection`. Drei Wege hinein, alle enden in `login()`; danach
findet jede View das Profil über `request.user`:
- **E-Mail-Link** (`/api/auth/email-link/` → Mail → `/app/login/link?token=…` im Frontend →
  `/api/auth/email-link/confirm/`), legt bei Bedarf das Konto an. Dieselbe Mail trägt einen
  Code für `/api/auth/email-code/`.
- **Passwort** (`/api/auth/login/`), nur mit bestätigter Adresse.
- **Strava-OAuth** (`code` → `POST /api/strava/auth/`): tauscht Token, findet das Konto über
  die `StravaConnection` oder legt `User`+`Profile`+Verbindung an. Ist schon jemand
  angemeldet, ruft das Frontend stattdessen `POST /api/strava/connect/` auf.
Der echte Name (`firstname`/`lastname` aus der Strava-Antwort) wird bewusst **nicht**
persistiert (kein DB-Feld, daher auch nicht im Admin sichtbar) — `StravaAuthCallbackView`
gibt ihn nur einmalig im Login-Response direkt aus `athlete_data` zurück, `GET /api/strava/me/`
liefert nur die `athlete_id`. Das Frontend cached den Namen für die Begrüßung clientseitig
in `localStorage` (`StravaService.setLoggedInUser`/`displayNameStorageKey`), nicht im Backend.
`StravaConnection.scope` hält die bei der **letzten** Anmeldung erteilten Strava-Rechte
(kommagetrennt). Strava ersetzt sie bei jeder Anmeldung: Ein normaler Kudos-Login nach dem
Freischalten im Radcomputer nimmt `activity:write` also wieder weg. Profile von vor dem
Feld haben `""`. `GET /api/strava/me/` liefert daraus `can_upload`/`private_routes`.
**Store-App** (Capacitor, `app_auth/app_session.py`): dieselbe Django-Session, aber im
Header statt im Cookie — die App läuft auf `https://localhost`, Cookies zur API-Domain gingen
dort nicht durch. Anfrage mit `X-Kudos-Client: app` → Session aus `X-Kudos-Session`, kein
Cookie; jede Antwort trägt den aktuellen Schlüssel in `X-Kudos-Session` (wechselt beim
Login, leer = abgemeldet), die App übernimmt ihn. `AppSessionMiddleware` ersetzt Djangos
`SessionMiddleware`, `AppSessionAuthentication` ist der DRF-Standard und prüft CSRF nur
für Cookie-Sessions (ein Header wird nie automatisch mitgeschickt). Alles an der Session
(`mark_email_login`, Logout, Ablauf) gilt unverändert. Für die Apps müssen `https://localhost` (Android) und `capacitor://localhost` (iOS)
in `CORS_ALLOWED_ORIGINS`.
**Nur Session-Auth**, kein JWT. `CsrfExemptSessionAuthentication`
(`app_auth/mixins.py`) nur auf den Anmelde-Endpoints und Logout. Jede View setzt `permission_classes` explizit.

### Dev-Mock ohne echten Strava-Login

Für lokale Entwicklung ohne Strava-OAuth-Roundtrip: `POST /api/dev/login/`
(`app_auth/api/dev_views.py::DevLoginView`) loggt einen festen Fake-Nutzer
(`app_auth/dev_auth.py::DEV_USERNAME`) **ohne Strava** ein — legt `User`+`Profile`
on-demand an und ruft `login()`, so sieht man lokal den Weg jedes Kontos ohne Strava. Die Route wird nur bei `settings.DEBUG=True` in
`app_auth/api/urls.py` registriert (existiert in Produktion also gar nicht), die View
prüft `DEBUG` zusätzlich selbst als zweite Absicherung. Passende Testdaten dazu liefert
das Management-Command `python manage.py seed_dev_data` (`app_maintenance/management/
commands/seed_dev_data.py`, ebenfalls nur mit `DEBUG=True` lauffähig): legt ein Bike,
montierte Komponenten (aus der bestehenden `component_templates`-Fixture) und eine
Ride-Historie (`source=recorder`, feste `external_id`s) mit synthetischen Wetterdaten an und berechnet `weather_wear_km` synchron
(kein Celery-Worker nötig). Die Fake-Routen sind **geschlossene Schleifen** mit passendem
`RideStream` (`_loop_route()`), nicht die frühere Zwei-Punkt-Gerade — nur so drehen sich
die Kurse über die Fahrt und die Windabschnitte auf der Karte unterscheiden sich
überhaupt. `--reset` löscht vorhandene Fake-Daten vorher, `--rides N`
steuert die Anzahl der Fake-Rides. Läuft weiterhin gegen die echte Postgres/PostGIS-DB
(kein SQLite-Fallback) — "fake" bezieht sich auf Auth-Roundtrip und Dateninhalt, nicht auf
die DB-Engine.

## Bekannte Lücken / Quirks (Stand: siehe Git-History für Aktualität)

- Der Strava-Push-Webhook läuft in Produktion (Subscription angelegt, Strava-App aktiv).
  Früher crashte die Subscription-Challenge, weil `STRAVA_VERIFY_TOKEN` fehlte; das Setting
  ist Pflicht, sonst lässt sich keine Subscription anlegen (siehe Env Vars unten).
- Migrationen, die von `app_dashboard` abhängen, nie mit `("app_dashboard", "__latest__")`:
  `app_maintenance/0025` tat das und bildete mit der ersten neuen Dashboard-Migration einen
  Zyklus (inzwischen auf `0009` gepinnt). `app_auth/0011` (Umbenennung) hängt bewusst vom
  letzten Bestandsstand jeder App ab, die noch `app_auth.stravaprofile` referenziert — auf
  einer frischen DB ordnet Django sonst ein CreateModel hinter die Umbenennung.
- `debug.log` ist aktuell in Git getrackt (siehe `git status`) — sollte vermutlich in
  `.gitignore`, prüfen bevor weitere Commits den Log-Diff aufblähen.
- `core/celery.py` ruft `app.autodiscover_tasks()` ohne Argumente auf — das sucht bei
  Celery+Django nur `<app_label>.tasks` (eine Ebene), nicht `<app_label>.api.tasks`. Weder
  `app_dashboard/tasks.py` noch `app_maintenance/tasks.py` existieren; alle echten Task-Module
  liegen unter `api/tasks.py`. Die bestehenden Tasks funktionieren offenbar nur, weil sie
  transitiv über `views.py`-Importe (`from .tasks import ...`) geladen werden. Neue Tasks
  müssen auf derselben Import-Kette reiten (siehe `recompute_weather_wear_for_bike` als
  Beispiel) — nach jedem Deploy mit `celery -A core inspect registered` verifizieren.
  Ausnahme: `app_notifications/tasks.py` liegt bewusst auf oberster Ebene (nicht unter
  `api/`), gerade weil seine Tasks von Celery Beat direkt per Namen aufgerufen werden (kein
  View importiert sie) — `autodiscover_tasks()` findet es dort nativ, ohne auf die fragile
  Import-Kette angewiesen zu sein.
- `ComponentTemplateSerializer.Meta.fields` hatte lange `default_in_group` und
  `maintenance_kind` vergessen, obwohl beide Felder im Model existieren und das
  Frontend-Model (`ComponentTemplate` in `maintenance.models.ts`) sie als vorhanden
  voraussetzt — die API lieferte sie einfach nicht mit. Sichtbare Folge: im
  Baugruppen-Anlegen-Dialog waren **alle** Teile-/Verbrauchsmaterial-Checkboxen
  unabhängig vom Katalog-Flag unchecked (`t.default_in_group` kam im Frontend als
  `undefined` an → falsy). Gefunden erst beim Durchklicken der echten UI per
  Playwright — API-Testskripte gegen `django.test.Client` hatten das nie bemerkt, weil
  sie die Rohdaten selbst prüften statt die Anzeige. Jetzt behoben; bei künftigen
  Serializer-Feldern im Zweifel gegen das Frontend-Model gegenchecken statt anzunehmen,
  dass "das Feld existiert ja im Model" ausreicht.
## Env Vars (`.env`, nicht committed)

`DJANGO_SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`,
`CSRF_TRUSTED_ORIGINS`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`,
`CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET`,
`STRAVA_VERIFY_TOKEN` (frei wählbarer Token für den `hub.verify_token`-Handshake beim
Anlegen der Push-Subscription, muss zu keinem externen Wert passen),
`AI_PROVIDER` (`gemini`|`groq`, Default `gemini`), `GEMINI_API_KEY`, `GEMINI_MODEL`,
`AI_GROUNDING_ENABLED` (Default `False`; `True` nur auf einem Key mit
Grounding-Kontingent, siehe `app_maintenance` oben),
`GROQ_API_KEY`, `GROQ_MODEL`, `BILLING_ENFORCED` (Default `False`; erst `True`, wenn Pro
verkauft wird), `PADDLE_ENV` (`sandbox`|`production`), `PADDLE_CLIENT_TOKEN` (öffentlich, für
den Browser), `PADDLE_PRICE_MONTHLY`/`PADDLE_PRICE_YEARLY` (Preis-Ids `pri_…`),
`PADDLE_WEBHOOK_SECRET`, `PADDLE_API_KEY` (Kündigen bei Kontolöschung), `WAHOO_CLIENT_ID`,
`WAHOO_CLIENT_SECRET`, `WAHOO_WEBHOOK_TOKEN` (selbst gewählt, steht auch im Portal von Wahoo), `FIELD_ENCRYPTION_KEYS` (kommagetrennte Fernet-Schlüssel
für `app_radcomputer/crypto.py`, der erste verschlüsselt, alle entschlüsseln → Rotation;
**ohne `DEBUG` Pflicht**, lokal aus `SECRET_KEY` abgeleitet; geht er verloren, sind die
gespeicherten Orte unlesbar — gehört ins Backup der `.env`), `EMAIL_BACKEND` (Default Djangos SMTP-Backend),
`EMAIL_HOST` (Default `smtp-relay.brevo.com`), `EMAIL_PORT` (Default `587`),
`EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` (Default `True`),
`DEFAULT_FROM_EMAIL` (Default = `EMAIL_HOST_USER`), `EMAIL_TIMEOUT` (Default `10` s; Konto-Mails
gehen synchron im Request raus), `THROTTLE_AUTH_LOGIN`/`THROTTLE_AUTH_EMAIL`/`THROTTLE_DATA_EXPORT`, `THROTTLE_BIKE_PASS` (60/min), `THROTTLE_BIKE_CLAIM` (10/min), `THROTTLE_LIVE_POSITION` (30/min), `THROTTLE_LIVE_WATCH` (60/min) (Default
`10/min`/`5/min`/`10/hour`), `RIDE_FILES_ROOT` (Default `<BASE_DIR>/ride_files`; die Originaldateien
selbst erfasster Fahrten — **nie in ein ausgeliefertes Verzeichnis legen**, gehört ins
Backup), `FRONTEND_URL` (Basis für die Links in E-Mails; **ohne `DEBUG` Pflicht** — fehlt der Wert, bricht der Start mit `ImproperlyConfigured` ab. Vorher griff still `http://localhost:3000`, wodurch **jede Produktions-Mail auf den Rechner des Empfängers verlinkte**; aufgefallen ist das erst an echten Mails. Dev-Default ist jetzt `http://localhost:4200`, wo `ng serve` läuft), `MAINTENANCE_EMAIL_CHECK_HOUR` (Default `7`, Stunde **beim Nutzer**, ab der die Nachricht am Morgen kommt). Die AI-Keys werden nur für die optionale
KI-Erklärung gebraucht — ohne sie liefert der Endpoint kontrolliert 503, der Rest der App
funktioniert unabhängig davon; E-Mail-Versand ist analog fehlertolerant
(`send_templated_email()` loggt und gibt `False` zurück statt zu werfen, auch bei fehlenden
`EMAIL_*`-Werten). Alle `EMAIL_*`-Settings sind bewusst generisch/env-gesteuert gehalten,
damit ein späterer Wechsel von Brevo auf einen eigenen SMTP-Server nur `.env`-Werte ändert,
keinen Code. Werte niemals in Doku oder Code-Kommentare übernehmen.

## Testing

Kein pytest, sondern DRF `APITestCase` über `python manage.py test`.
- `app_dashboard/tests.py`: `StravaSyncView` (Dispatch, No-Double-Dispatch, Auth-Required),
  `run_strava_sync`-Task (Success, 403-Reconnect, Generic-Failure) via `unittest.mock`,
  `ActivitySummaryViewTests` (KI-Fahrt-Zusammenfassung, Caching/Refresh, `requests.post`
  gemockt über `app_maintenance.api.ai_providers.requests.post`).
- `app_dashboard/test_weather_timezone.py`: Open-Meteo wird mit `timezone=auto` gefragt,
  ein Schauer während der Fahrt landet im Fenster der Fahrt, der Backfill erfasst auch
  Fahrten ohne GPS-Stream.
- `app_dashboard/test_ride_rain.py`: Zuordnung der 15-Minuten-Werte, fehlende Werte gelten
  als unbekannt statt trocken, Stunden-Fallback nach Fahrtanteil, Streckenpunkte nur mit
  eigener Einwilligung und gerundet, keine Koordinaten im Log.
- `app_dashboard/test_weather_backfill.py`: Zustimmen startet genau eine Kette, Widerruf mittendrin
  stoppt sie vor der nächsten Abfrage, nichts ohne Einwilligung, Häppchen und Ausfall von
  Open-Meteo, keine Koordinaten im Log. `app_auth/test_weather_prompt.py`: wann gefragt wird.
- `app_dashboard/test_road_wetness.py`: Regenstufen, Verdunstung (jeder Treiber trocknet
  schneller, fehlende Werte rechnen vorsichtig), Guss vor dem Start zählt an grauen Tagen und
  nicht bei Sonne, kurzer Schauer zählt mit seiner Dauer plus nasser Straße, `before`-Block
  wird gespeichert.
- `app_dashboard/test_aero.py`: `api/aero.py` an **simulierten** Fahrten mit bekannter
  Wahrheit (konstante Leistung, Tempo aus derselben Bilanz, echter Wind; die Auswertung
  bekommt einen um 1 m/s falschen Modellwind): Positionsvergleich trifft −12,5 %, nur
  Gegenrichtungen → kein Vergleich, absoluter CdA und Windfehler mit mehreren Richtungen,
  eine Richtung → kein absoluter Wert, ohne Wetter, erkannte Wechsel, Rauschen allein
  schlägt keinen Wechsel vor, Wechsel an der Kurve ohne Marke → kein CdA, gemeinsames
  Rechenbeispiel mit dem Frontend. `app_dashboard/test_aero_api.py`: Rohdaten aus TCX/GPX,
  Import mit Marken, Endpoint samt Cache-Schlüssel, Namen/Grundposition aus den
  Radcomputer-Einstellungen, nachträgliches Zuordnen, Verlauf, Gewichte, Positionsliste.
- `app_dashboard/test_wind.py`: reine Formel-Tests (`SimpleTestCase`, keine DB) für
  `api/wind.py`. Kernfall ist `OutAndBackTests` — Hin-und-Rück-Route bei konstantem Wind
  muss auf dem Hinweg Gegenwind, auf dem Rückweg Rückenwind und im Mittel ~0 liefern;
  genau das war mit der alten Start-Ziel-Berechnung nicht der Fall. Dazu
  zirkuläre Windrichtungs-Interpolation, grober Fallback ohne Stream,
  Distanzgewichtung des Durchschnitts und die Vorzeichen-Konvention
  (positiv = Gegenwind), an der die UI-Einfärbung hängt.
- `app_maintenance/tests.py`: `ComponentCheckTests` (Custom-Warn-Days, Overdue/Critical,
  `condition_pct`-Rejection, Release via Check mit Snooze, Auth-Required, Wetter-Achse
  treibt `warn_status_overall`), `ComputeWearAsOfProjectionTests` (Tage-Achse-Projektion für
  die Fahrt-Vorhersage-Warnung, `as_of` defaultet auf heute).
- `app_maintenance/test_weather_wear.py`: `WeatherWearCalculatorTests` (reine Formel, keine
  DB), `WeatherWearServiceTests` (Recompute gegen echte `Ride`-Objekte, `prior_weather_km`
  wird draufaddiert statt überschrieben, ohne neue Zahlen bleibt der Zeitstempel stehen),
  `ComponentWeatherExplanationViewTests` (KI-Endpoint, `requests.post` gemockt in
  `ai_providers.py`, inkl. Zweit-Prüfung durch das jeweils andere Gemini/Groq-Modell:
  bestandene Prüfung liefert die Antwort direkt, durchgefallene Prüfung löst genau eine
  Neugenerierung aus), `ComponentCheckInstructionsViewTests` (KI-Prüfanleitung, Caching,
  Invalidierung durch Status-Änderung nach Freigabe), `BikeConditionReportViewTests`
  (KI-Zustandsbericht, Caching, Invalidierung durch neuen Ride-Import),
  `RecomputeWeatherWearForBikeTaskTests` (löst nach erfolgreicher Neuberechnung
  `app_notifications.tasks.check_component_warnings_for_bike` aus, aber nicht bei Fehlschlag),
  `WeatherWearParkedAssemblyTests` (Fahrten aus einer Parkphase zählen nicht mit, ohne
  Parklücke zählt alles seit Einbau, ein geparkter Satz sammelt nichts Neues).
- `app_maintenance/test_indoor.py`: Rollenfahrten zählen auf km-, Wetter-, Fahrt- und
  Intervall-Rechnung für dieselben Teile, Trennen von Strava ändert keine Zahl, Import und
  Korrektur (`indoor`), kein Wetter für virtuelle Orte.
- `app_maintenance/test_usage_periods.py`: reine Fenster-Arithmetik aus `api/usage.py`
  (`SimpleTestCase`, keine DB — im Stil von `app_dashboard/test_wind.py`): `RideLedgerTests`
  (halboffene Fenster, Summen über mehrere Fenster), `ClipWindowsTests` (Baseline nach
  Prüfung/Erledigung), `IntersectWindowsTests` (Rückdatieren überspringt die Kellerzeit),
  `RideClockTests` (die Uhr der Fahrten, `moment_for`), `BackfillConversionTests` (die
  Umrechnung aus Migration `0025` verschiebt keine angezeigten km).
- `app_maintenance/test_consistency.py`: Text und Ampel widersprechen sich nicht
  (`wear_basis`, Freigabe, Snooze auf der Wetter-Achse, nachgetragene Vor-km), Rückdatieren
  zählt keine Fahrt doppelt, Zurücknehmen löst keine zweite Mail aus.
- `app_maintenance/test_part_lifecycle.py`: **die Abläufe der Teile-Verwaltung, von der
  API aus durchgespielt** (`api/lifecycle.py`) — jeder Test war im alten Stand falsch
  oder unmöglich. `TireSwapTests` (km zählen immer für den Reifen, der drauf ist; jede
  Fahrt gehört genau einem; Regal vs. ausgemustert; Alter läuft über Wechsel weiter;
  Wetter-Achse zählt beim Hin-und-Her nicht doppelt; rückdatierter Tausch zählt ab dem
  Morgen; Tausch vor dem Einbau/in der Zukunft → 400), `LateRideTests` (nachimportierte,
  gelöschte und umgehängte Fahrten landen beim richtigen Teil, `recompute_bike` erreicht
  auch Teile im Regal), `WheelSwitchTests` (**der Kernfall**: Carbon ↔ Alu wechselt den
  ganzen Satz und nur die Beläge, nicht die Bremse; der Rückweg findet den alten Belag
  ohne Einrichtung; die Vorschau verspricht, was passiert; geparkte Laufräder sammeln
  keine km und bleiben aus der Bike-Ampel), `WheelRetireTests` (Laufrad, Satz oder
  einzelnes Teil ausmustern, Ersatzteile bleiben Ersatz, gemeinsam Ausgemustertes kommt
  gemeinsam zurück), `MoveBetweenWheelsTests` (Reifen nimmt seine km mit),
  `UndoReplaceTests`, `LinkValidationTests`, `AreaHasOneInstanceTests`, `CrudTests` (inkl. Lösch-Bestätigung,
  Athleten-Scoping, Auth), `CustomTemplateTests` (eigene Vorlagen sind privat),
  `IntervalBaselineTests`, `BulkInstalledAtOnParkedWheelsTests`, `NotificationDedupeTests`,
  `StatusFieldTests` (Constraint gegen zwei montierte Teile je Slot, Zeiträume folgen dem
  Status).
- `app_maintenance/test_brakes.py`: Regenaufschlag am Tretlager (nur hinten, nur bei Nässe,
  Wechsel rechnet neu), Bremse je Seite setzen (vorne nie am Tretlager),
  Ableitung aus den Teilen, Katalog und Kudo bieten nur passende Bremsteile an.
- `app_maintenance/test_calibration.py`: Messwerte → Zustand, Restlebensdauer nach der Prüfung,
  eigene Lebensdauer; Kalibrierung an **simulierten** Teilen mit bekanntem Regengewicht, wessen
  Daten zählen (Einwilligung, kein Strava), Sperren, Vorschau = Ergebnis, Freigabe/Rücknahme.
- `app_maintenance/test_merge_area_twins.py`: `MergeUngroupedAreaTwinsTests` — Migration
  `0027` legt ungruppierte Alt-Plätze in den Platz ihres Bereichs zusammen; Kopplungen
  überleben, sind beide Plätze belegt, bleibt alles stehen.
- `app_maintenance/test_ai_diagnose.py`: `manage.py ai_diagnose` gibt nie einen Key-Wert
  aus und unterscheidet fehlenden/ungültigen Key, Rate-Limit, falsches Modell, Timeout.
- `app_maintenance/test_assemblies.py` (Auszug): `AssemblyStatusFieldTests` — die drei
  Properties lesen aus `status`; der partielle Unique-Constraint greift auch dann, wenn
  `clean()` gar nicht läuft (Test setzt per `.update()` eine zweite Instanz auf `active`
  und erwartet `IntegrityError`); mehrere `parked`/`retired` je Gruppe bleiben erlaubt;
  `status` ist per PATCH nicht schreibbar; `is_active`/`is_parked` stehen weiter im
  Response.
- `app_maintenance/test_bike_assistant.py` (Auszug): `KudoPromptTests` (Format-Beispiel
  darf keine echten Katalog-IDs benutzen, `default_in_group` steht im Prompt, keine
  `?`-Platzhalter mehr in der Lebensdauer) und `KudoSpecConsistencyTests` (Umwerfer bei
  1x wird abgewählt, Di2-Akku ohne elektronische Schaltung ebenso, ohne `spec` bleibt
  alles stehen, Widersprüche werden abgewählt statt gelöscht, `researched` lügt nicht,
  Grounding wird nur bei `AI_GROUNDING_ENABLED` angefragt — und ein 429 darauf fällt
  auf reines Modellwissen zurück, statt den Nutzer ohne Vorbelegung stehenzulassen).
- `app_maintenance/test_assembly_grouping.py`: `GroupKindTests` (Wechsel zwischen zwei
  Bereichen wird abgelehnt, ein Bereich ohne aktive Instanz darf wieder drauf),
  `MountPositionTests` (Regressionstest gegen die Migrations-Daten: Kassette ist fest
  `rear`, obwohl „hinten" nicht im Namen steht; nur die Laufradsätze sind `assembly`).
- `app_maintenance/test_installed_at.py`: `BackdatedInstallTests` (rückdatiertes
  Einbaudatum zieht die Nutzungsperiode mit; ein später eingebautes Teil verkürzt sie
  nicht), `BulkInstalledAtTests` (`installed-at/` setzt alle Teile und Perioden, lässt
  sich auf eine Baugruppe begrenzen, lehnt Zukunftsdaten ab), `AssemblyAddItemTests`
  (Nachtragen von Teil bzw. Verbrauchsmaterial, Duplikat und gruppenfremdes Template
  werden abgelehnt), `PeriodOverlapTests` (Rückdatieren überspringt die Zeit, in der die
  Baugruppe im Keller lag — sonst stünde sie über der Gesamtleistung des Rads).
- `app_maintenance/test_query_counts.py`: `QueryScalingTests` — Regressionstests gegen
  N+1. Bewusst **keine** festen Query-Zahlen (die wären bei jeder Serializer-Änderung rot),
  sondern die Invariante: dieselbe Route mit 3 und mit 15 Slots muss gleich viele Queries
  brauchen (`/bikes/`, `/bikes/<id>/`, `/bikes/<id>/assemblies/`). Dazu: Ride-Geometrie
  darf in der Bike-Liste nicht geladen werden, `with_total_distance()` macht
  `total_distance_km` query-frei (ohne Annotation bleibt der Aggregat-Fallback), und
  `mounted_component` muss den Prefetch-Cache nutzen.
- `app_maintenance/test_assemblies.py`: `AssemblyCreateTests` (atomar Slots+Components+
  Intervalle, überspringt `include:false`, lehnt template-fremd/Consumable-in-Parts ab,
  Bike-Typ-Mismatch → 400, zweite Instanz derselben Gruppe entsteht geparkt bzw. verdrängt
  mit `activate:true`, `BikeAssembly.clean()`-Invariante,
  Auth), `AssemblyListTests` (`assemblies`/`parked_assemblies`/`ungrouped_slots`/
  `spare_components`/`available_groups` — Gruppe mit aktiver Instanz bleibt in
  `available_groups` enthalten, nur mit `has_active_instance: true` markiert statt
  herausgefiltert, `assembly_km` = Summe der Nutzungszeiträume (nicht mehr der
  Einbau-km-Stand des ältesten Teils — ein einzelner Reifenwechsel darf die Laufleistung
  des Satzes nicht zurücksetzen), `worst_status` bezieht
  überfällige Intervalle ein), `AssemblyActivateTests` (Wechsel parkt die
  andere Instanz ohne sie auszumustern, Hin- und Zurückwechseln, ausgemusterte lassen sich
  nicht wieder aufziehen, Ausmustern schließt die Zeiträume der Teile, Athleten-Scoping,
  Auth), `ParkedAssemblyWearTests` (geparkter Satz sammelt keine km, altert aber weiter in
  Tagen; seine Slots verschwinden aus der Bike-Übersicht), `AssemblyOutsideTheApiTests`
  (Baugruppen und Teile aus Admin/`seed_dev_data` öffnen ihre Zeiträume per `save()`
  selbst und zählen ab dem Einbautag), `AssemblyReuseExistingComponentTests` ("vorhandene
  Komponente übernehmen": Slot wird umgehängt statt eine zweite Component anzulegen, der
  Verlauf bleibt erhalten, Ablehnung bei fremdem Bike/bereits gruppiertem Slot/
  Template-Mismatch/fehlendem montierten Teil), `AssemblyReuseSpareComponentTests`
  (`reuse_component_id`: das Teil zieht in einen frischen Slot um, seine bisherigen km
  und das Alter bleiben, Ablehnung bei noch montiertem/fremdem Teil/Template-Mismatch,
  gegenseitiger Ausschluss mit `existing_slot_id`) — Regressionstest für den Prod-Bug, bei
  dem ein ausgemustertes Teil (Mavic-Felge) nirgends mehr als Übernahme-Vorschlag auftauchte,
  `test_spare_components_lists_every_candidate_for_a_template` (mehrere ausgebaute Teile
  desselben Templates fallen in `spare_components` nicht auf einen Kandidaten zusammen —
  Regressionstest dafür, dass eine Datums-Heuristik dort regelmäßig danebenlag),
  `CassetteBelongsToRearWheelGroupTests`
  (Regressionstest gegen die echten Migrations-Daten: Kassette gehört zu "Laufrad hinten",
  nicht mehr zu "Antrieb").
- `app_maintenance/test_intervals.py`: `MaintenanceIntervalStatusTests` (km-/Tage-Ratio,
  `as_of`-Projektion der Tage-Achse, `unknown` ohne Grenzen), `MaintenanceIntervalLogViewTests`
  (`/log/` setzt Baseline zurück + hängt `MaintenanceLog` an, explizite Werte,
  Athleten-Scoping, Ad-hoc-Intervall anlegen/löschen).
- `app_maintenance/test_bike_pass.py`: öffentlicher Pass ohne Person und ohne Strava-Zahlen,
  Übergabe-Schlüssel, und dass Ampel, km und Wetter-km beim Käufer genau so stehen wie vorher.
- `app_maintenance/test_history.py`: `BikeHistoryTests` — Einbau/Prüfung/Pflege neueste
  zuerst; **Kernfall** Laufradwechsel: der Reifen auf dem Laufrad bekommt neue Zeiträume,
  im Verlauf steht trotzdem nur ein „eingebaut" und das Auf-/Abziehen des Satzes; am
  selben Tag der Satz vor seinen Teilen; Ausmustern ist nicht zusätzlich „abgezogen";
  Bereiche erzeugen kein Aufziehen; ein Tausch ist ein Eintrag mit den km des alten Teils
  (Vor-km zählen mit, zwei Tausche am selben Tag bleiben zwei); Query-Zahl wächst nicht mit den Einträgen; fremdes
  Rad 404, Auth. Achtung beim Aufbau: eine **aktive** Baugruppe legt sich beim Speichern
  selbst einen offenen Zeitraum an — wer Zeiträume vorgeben will, legt sie geparkt an.
- `app_maintenance/test_year_stats.py`: `BikeYearStatsTests` — nur Fahrten des Jahres,
  die Silvesterfahrt bleibt in ihrem Jahr, Regenaufschlag entspricht dem gekappten
  Multiplikator und landet beim Treiber Regen, Trockenjahr ohne Aufschlag, nur Kategorien
  montierter Teile, ungültiges/zukünftiges Jahr 400, fremdes Rad 404, Auth.
- `app_maintenance/test_next_ride.py`: `NextRideForecastTests` (ohne genug Fahrten keine
  Prognose, aber `ride_count`/`min_rides`; Datum/Strecke/`days_until`; ein Teil, das die
  nächste Fahrt über die Grenze schiebt, erscheint, ein weit entferntes nicht; Intervalle
  werden um die Strecke projiziert; Pause → `is_overdue`; fremdes Rad 404, Auth).
- `app_maintenance/test_ride_wear_impact.py`: `RideWearBreakdownTests` (Regenfahrt kostet
  mehr als dieselbe Trockenfahrt; Historie: zum Fahrtzeitpunkt montierte Teile zählen,
  nie montierte Ersatzteile nicht), `RideMultiplierDetailTests`,
  `ActivityWearImpactViewTests` (Caching, Invalidierung bei Komponenten-Änderung, und
  vor allem: ein KI-Ausfall liefert weiterhin 200 mit den Zahlen, kein 503).
- `app_maintenance/test_segment_wear.py`: `AttachSegmentWearTests` (Summe = `extra_km`
  der Kategorie, Aufschlag landet im Regen, ohne Abschnittswetter nach Länge verteilt)
  und `WearImpactSegmentProfileViewTests` (Länge passt zu `wind_segments`, Schauer am
  Ende landet in der zweiten Hälfte).
- `app_maintenance/test_bike_assistant.py`: `KudoCatalogGuardTests` — die eigentliche
  Sicherheitsgrenze. Erfundene `template_id`s, Templates aus einer fremden Gruppe und
  als Teil ausgegebenes Verbrauchsmaterial müssen serverseitig herausfallen; dazu
  ```json-Fences, kaputtes JSON und Provider-Ausfall. `KudoModelSuggestionTests`
  (leere Liste = „Hersteller unbekannt" vs. `None` = „KI kaputt" — ein Unterschied),
  `AssistantEndpointTests` (503-Pfad, fremdes Bike → 404, Auth).
- `core/test_texts.py` (jeder Text und jeder Katalogname ist übersetzt, Platzhalter stimmen, die
  `.mo` sind aktuell), `core/test_region.py` (Maße, Zahlen, Datum), `app_auth/test_language.py`
  und `app_maintenance/test_language.py` (Header, Konto, Katalognamen, KI-Text je Sprache).
- `app_notifications/test_frontend_url.py`: `FrontendUrlInEmailsTests` — kein Link in
  einer Mail zeigt auf localhost, und die Basis-URL kommt ausschließlich aus
  `settings.FRONTEND_URL` (nichts im Template festverdrahtet). Regressionstest gegen den
  Produktionsfehler, bei dem der stille Default jede Mail auf den Empfängerrechner
  verlinkte.
- `app_notifications/tests.py`: `SendTemplatedEmailTests` (Opt-out-Flag, fehlende
  E-Mail-Adresse), `PredictNextRideDateTests` (Median-Vorhersage, Clamping bei
  Überfälligkeit auf "heute", zu wenig Historie → `None`), `CheckComponentWarningsTests`/
  `CheckComponentWarningsForBikeTests` (Sammel-Mail, Dedupe via
  `last_warn_notified_status`, Eskalation löst erneuten Versand aus, gemeinsamer Dedupe
  zwischen event- und tages-getriggertem Check), `CheckBikeUnsafePredictionsTests`
  (Projektion, Ausschluss bereits heute kritischer Teile, Dedupe via
  `predicted_unsafe_notified_for_date`), `IntervalNotificationTests` (überfälliges
  Intervall löst die Warn-Mail aus, Dedupe, „Erledigt“ leert ihn, Intervall in der
  Vorhersage, ein kritisches Teil schaltet die Vorhersage für die übrigen nicht ab),
  `SendWelcomeEmailTaskTests`.
  Dazu `HtmlToPlaintextTests` (Stylesheet-Inhalt und HTML-Entities dürfen nicht im
  Plaintext-Teil landen). `app_notifications/test_presentation.py` (`SimpleTestCase`,
  Stubs statt DB): `WearLineTests` (dieselbe Restwert-Regel wie das Frontend — km inkl.
  Wetteraufschlag gegen Tage, „drüber" zählt weiter, Singular „1 Tag"),
  `app_maintenance/test_ride_day_weather.py`: Fahrfenster statt Tageswerte, keine Abfrage
  ohne Einwilligung bzw. jenseits des Horizonts, gerundete Koordinaten, Ausfall wird nicht
  gecacht, Verschleiß-Satz (Regen nennt Antrieb + Kette, Plural-Verb), Mail-Wortlaut.
  `GroupingAndSubjectTests` (je Rad, Dringendstes zuerst, Betreff nennt das Teil,
  deutsches Datum) und `RenderedWarningMailTests` (Link aufs Rad, kein roher Slug und
  kein „? km" im sichtbaren Text).
- `app_auth/test_email_login.py`: Registrierung per Link (kein Passwort bei der
  Registrierung, gleiche Antwort für bekannte/unbekannte Adresse), Login-Link einmalig und
  15 min gültig, Konto-Link 3 Tage, manipulierte Tokens, Adress-Drossel, Passwort setzen /
  ändern / vergessen, Bestätigung einer neuen Adresse, `email_in_use`,
  `strava/connect/` (Rad-Abgleich per Name, 409 bei fremdem bzw. zweitem Strava-Konto).
  `app_auth/test_without_strava.py`: ein Konto ohne Strava nutzt Räder und Fahrten,
  Strava-Endpoints sagen `strava_not_connected`. `app_auth/test_profile_migration.py`:
  `0011`/`0012` gegen das echte Schema (Tokens wandern mit, FKs bleiben, Altprofil ohne User
  bekommt einen, Rückweg).
- `app_dashboard/test_ride_import.py`: Parser (GPX, TCX, FIT über den echten Decoder mit
  selbst geschriebenen Dateien aus `ride_file_samples.py`, Entity-Bombe, Route ohne Zeit),
  Import (Ortszeit-Konvention, Zone aus dem Startpunkt, Idempotenz, `duplicate_ride`,
  private Datei, Wetter nur mit Einwilligung), manuelle Fahrt, Bearbeiten und Löschen.
  `app_dashboard/test_strava_roundtrip.py`: Upload-Schritte, „duplicate of" verknüpft,
  Webhook vor Upload-Ende verknüpft statt zu importieren, Kopie wird entfernt,
  Webhook-`delete`/-Widerruf, und **der Kernfall Trennen: Ampel, km, Wetter-km und
  Intervall-km sind vorher und nachher identisch**.
  `app_dashboard/test_ride_figures.py`: die drei Kennzahlen je Quelle, Stravas geschätzte Watt
  bleiben leer, Nachfüllen ändert Name und Rad nicht, Bearbeiten samt Übertragung an Strava.
- `app_auth/tests.py`: `CurrentUserSettingsTests` (GET/PATCH `me/`, `needs_email`,
  Nachholen der Willkommens-Mail beim ersten Setzen einer Adresse — und nur dann),
  `StravaAuthCallbackWelcomeEmailTests` (Willkommens-Mail-Trigger nur bei
  Erstanlage eines Profils, nicht bei Re-Login) — sonst keine weiteren Tests für `app_auth`.
  `app_auth/test_privacy.py`: `AdminHidesEmailTests` (Adresse weder in `list_display`
  noch in den Fieldsets noch in `search_fields`), `EmailStaysOutOfLogsTests` (ein
  fehlgeschlagener Versand loggt die Athleten-Id statt der Adresse),
  `AccountDeletionTests` (Bestätigung ist Pflicht, Löschen entfernt User, Profil, Bikes,
  Rides und Komponenten, Session ist danach weg, fremde Athleten bleiben unberührt).
  `app_auth/test_export.py`: Datenexport enthält alles vom Konto (Fahrten mit Strecke und
  Stream, entschlüsselte Orte), keine Tokens/Geheimtexte und nichts von anderen Konten.
  `app_dashboard/test_partner_policy.py`: keine KI-Texte zu Strava-Fahrten (auch nicht aus
  dem Cache), wohl aber zu hochgeladenen Radcomputer-Fahrten; Teile/Rad nur blockiert, wenn
  eine Strava-Fahrt in ihren Zeiträumen liegt; Migration `0033` löscht nur Betroffenes.
  `app_dashboard/test_strava_deleted.py`: auf Strava Gelöschtes wird entfernt bzw.
  entknüpft, der Backfill löscht nur bei 404 auf Streams **und** Aktivität.
  Den Webhook samt Rückfrage bei Strava deckt `test_strava_roundtrip.py` ab.
- `app_wahoo/tests.py`: `FakeWahoo` spielt die Cloud API samt wechselnden Tokens und Anfragelimit;
  Verbinden nur aus der eigenen Sitzung, Webhook, Import, alte Fahrten, Trennen mit stehendem Verschleiß.
- `app_billing/tests.py`: ohne `BILLING_ENFORCED` hat jeder Pro; gültig/abgelaufen/gekündigt/
  pausiert; Pro-Endpoints → 403 `pro_required`, freie bleiben frei, erst der zweite
  Laufradsatz ist Pro; Webhook nur mit gültiger, frischer Signatur, Kündigung zum
  Periodenende, ältere Ereignisse beleben nichts wieder; Kontolöschung kündigt das Abo bzw.
  bricht bei Fehlschlag ab; `grant_pro` schenkt ein Jahr, nur einmal; Vorhersage-Mails nur mit Pro.
- `app_radcomputer/test_live.py`: Link, Spur in Stücken und nach Funklöchern, Löschen mit dem Ende
  der Fahrt, was die öffentliche Antwort zeigt und was nicht, Aufräumen.
- `app_radcomputer/tests.py`: Upload/Routen/Token-Refresh, Einstellungen, Orte (verschlüsselt),
  Wind; `RadcomputerLayoutSettingsTests` (Kartenstil, `data_pages` nur nach Form geprüft,
  unbekannte Feldschlüssel erlaubt) und `ActivityCompleteTests` (Tags per PUT, sofortiger
  Import, fremdes Rad/fremde Aktivität abgelehnt, schon importierte Fahrt wechselt das Rad).

---

## Django & DRF Best Practices

### 1. Python & Django Code Style

- Nutze striktes Type Hinting für alle Funktions- und Methodensignaturen.
- Halte dich an das Prinzip: **"Fat Models, Thin Views"** – Business-Logik gehört in Models, Custom Managers oder Services, nicht in die View.
- Nutze `path()` anstelle von veraltetem `re_path()`, es sei denn, es ist absolut notwendig.
- Verwende immer `get_user_model()` anstelle von Direktimporten des User-Models.

### 2. ORM & Performance

- **N+1 Query-Verbot:** Verwende immer `select_related()` für ForeignKeys/OneToOne-Beziehungen und `prefetch_related()` für ManyToMany-/Reverse-ForeignKeys.
- Setze sinnvolle Datenbank-Indizes (`db_index=True` oder `Meta.indexes`) für Felder, nach denen häufig gefiltert oder sortiert wird.
- Nutze `.exists()` und `.count()` effizient, statt ganze QuerySets zu evaluieren.

### 3. Django REST Framework (DRF) Conventions

- **Class-Based Views:** Bevorzuge `ModelViewSet` oder generische Views (`ListCreateAPIView`, etc.) gegenüber API-Decorators (`@api_view`).
- **Serializers:** Bevorzuge `ModelSerializer`. Deklariere Felder immer explizit in `fields = [...]`, verwende niemals `fields = '__all__'`.
- **Validation:** Implementiere Validierungslogik in Serializer-Methoden (`validate_<field_name>` oder `validate()`).
- **Routers:** Registriere ViewSets sauber über DRF `DefaultRouter` oder `SimpleRouter`.

### 4. Security & Permissions

- Setze **niemals** `DEBUG = True` im Produktionskontext (prüfe Umgebungsvariablen via `python-dotenv` oder `django-environ`).
- Jedes API-Endpoint benötigt explizite `permission_classes`. Standardmäßig sollte `IsAuthenticated` oder sicherer aktiv sein.
- Nutze Djangos eingebaute Security-Features (CSRF-Schutz, Password Hashing, XSS-Schutz). Store Secrets niemals in `settings.py`.

### 5. Testing Requirements

- Schreibe für jede neue API-Komponente Unit- oder Integrationstests (bevorzuge DRF `APITestCase`).
- Teste sowohl den "Happy Path" (200/201 OK) als auch Edge Cases (400 Bad Request, 403 Forbidden, 404 Not Found).

---

## Pflege dieser Datei

Diese Datei soll mit dem Projekt mitwachsen. Wenn sich während einer Session etwas als
falsch/veraltet herausstellt, oder eine neue App/ein neues Model/ein wichtiger Endpoint
hinzukommt, aktualisiere den passenden Abschnitt oben (nicht nur "Bekannte Lücken" anhängen,
sondern die Doku korrigieren). Keine Secrets, keine Task-spezifischen Details, keine
chronologischen Change-Logs — nur dauerhaft gültiges Architektur-/Konventionswissen.
