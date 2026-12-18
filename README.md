# BruteForce

A small single-user Flask + SQLite app for logging workouts from your phone.

- Tap an activity, check the numbers (pre-filled from your last entry), tap **Save**.
- Date and time are recorded automatically. Open "Note or a different time" to backfill.
- Add, rename, reorder, hide and delete activities, and define what each one measures
  (Distance km, Reps, Weight kg, ...) under the **Activities** tab.
- History with edit/delete, and a CSV export (one row per measurement).
- All-time totals on the main page: active days plus the sum of each measurement. Untick
  "Add up in totals" on measurements where a sum is meaningless (e.g. Weight).

## Files

    app.py              all the Python (routes, database, login)
    templates/          HTML pages (Jinja)
    static/style.css    styling (light and dark mode)
    static/app.js       tiny helpers (select-on-focus, confirm dialogs, double-tap guard)
    data/               created on first run: workouts.db and secret_key (back this up)

## Try it locally

    python3 -m venv venv && . venv/bin/activate
    pip install -r requirements.txt
    flask --app app set-password            # choose a password (10+ characters)
    BRUTEFORCE_INSECURE_COOKIES=1 flask --app app run --debug

Open http://127.0.0.1:5000. `BRUTEFORCE_INSECURE_COOKIES=1` is only for local testing over
plain HTTP; the login cookie is HTTPS-only otherwise.

## Deploy on a server

1. Copy the folder to the server (for example `/opt/workout-tracker`), create the venv and
   install requirements as above, then run `flask --app app set-password` as the user that
   will run the service.
2. Run it with gunicorn under systemd. Example `/etc/systemd/system/bruteforce.service`:

       [Unit]
       Description=BruteForce
       After=network.target

       [Service]
       User=workouts
       WorkingDirectory=/opt/workout-tracker
       Environment=BRUTEFORCE_PROXY=1
       Environment=APP_TZ=America/Halifax
       ExecStart=/opt/workout-tracker/venv/bin/gunicorn -w 2 -b 127.0.0.1:8081 app:app
       Restart=on-failure

       [Install]
       WantedBy=multi-user.target

   Then `systemctl enable --now bruteforce`.
3. Put it behind your web server with HTTPS (a dedicated subdomain is simplest).
   nginx:

       location / {
           proxy_pass http://127.0.0.1:8081;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto $scheme;
       }

   Apache (with mod_proxy and mod_proxy_http):

       ProxyPreserveHost On
       RequestHeader set X-Forwarded-Proto "https"
       ProxyPass / http://127.0.0.1:8081/
       ProxyPassReverse / http://127.0.0.1:8081/

4. On your phone, open the site and use "Add to Home Screen" for one-tap access.

## Settings (environment variables)

| Variable | Purpose |
|---|---|
| `APP_TZ` | Time zone for timestamps, e.g. `America/Halifax`. Defaults to the server's clock. |
| `BRUTEFORCE_PROXY=1` | Trust one reverse proxy for client IP and HTTPS (needed behind nginx/Apache). |
| `BRUTEFORCE_DATA_DIR` | Where the database and secret key live. Defaults to `./data`. |
| `BRUTEFORCE_INSECURE_COOKIES=1` | Local HTTP testing only. |

## Security notes

- Passwords are stored hashed; sessions last 60 days; five failed logins from one address
  locks login for 15 minutes (counter resets if the service restarts).
- Every form carries a CSRF token and cookies are HttpOnly, SameSite=Lax and HTTPS-only.
- Keep `data/` out of any web-served directory and back it up (`workouts.db` is the whole record).

## Where to go next (good Flask exercises)

- Charts on the History page (weekly distance, best sets).
- A calculated pace field for runs.
- A "personal best" badge when a new entry beats your previous best.
