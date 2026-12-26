# Setup

This page covers running MyTrackz with Docker. There is no published image, so Docker builds MyTrackz from the source code on your machine. The first build takes a few minutes.

## Prerequisites

- Docker with the Compose plugin
- Git

## 1) Get the code

```bash
git clone https://github.com/RichardFelix/MyTrackz.git
cd MyTrackz
```

## 2) Choose a database

**SQLite** is enough for most personal installs and needs no extra setup. It uses `docker-compose.yml` and keeps the database in the `db` folder.

**PostgreSQL** uses `docker-compose.postgres.yml`. Make two changes to that file before the first start:

1. The example names the original Yamtrack image. Replace the `image:` line of the `yamtrack` service so it builds MyTrackz instead:

    ```yaml
    services:
      yamtrack:
        build: .
        image: yamtrack:local
    ```

2. Replace the example database password. `DB_PASSWORD` in the `yamtrack` service and `POSTGRES_PASSWORD` in the `db` service must match.

!!! note
    The service, container, and image are still called `yamtrack`, after the project MyTrackz is based on. Commands in these docs use that name.

## 3) Update the environment values

Edit the `environment:` list of the `yamtrack` service. Set your time zone:

```yaml
- TZ=America/New_York
```

If you run MyTrackz behind a reverse proxy, also set `URLS`. See [Reverse proxy setup](#reverse-proxy-setup).

A secret key is generated on first start and saved as `secret_key` in the mounted `db` folder (`config` in the PostgreSQL example), so there is nothing to set. To manage the key yourself, add a long random value:

```yaml
- SECRET=<long random value>
```

API keys can wait: most sources work with the bundled keys, and you can add your own in the app later. For the full list of settings, see [Environment Variables](env-variables.md).

## 4) Start MyTrackz

For SQLite:

```bash
docker compose up -d --build
```

For PostgreSQL:

```bash
docker compose -f docker-compose.postgres.yml up -d --build
```

## 5) Create your account

Open MyTrackz at:

```text
http://localhost:8000
```

If you changed the port mapping in the Compose file, use the port you configured.

The first account becomes the admin, and a short walkthrough helps you pick your settings and add API keys. To stop anyone else from signing up afterwards, add this and start MyTrackz again:

```yaml
- REGISTRATION=False
```

## Updating

Back up first (see [Backups](administration.md#backups)), then fetch the latest code and rebuild:

```bash
git pull
docker compose up -d --build
```

For PostgreSQL, add `-f docker-compose.postgres.yml` as you did when starting. Database changes are applied when the container starts.

If `git pull` refuses because you edited a Compose file, run `git stash`, `git pull`, then `git stash pop`.

## Reverse proxy setup

`URLS` tells MyTrackz which public addresses to trust. It is required for forms, OAuth sign-in, and webhooks to work through a proxy.

```yaml
services:
  yamtrack:
    environment:
      - URLS=https://mytrackz.mydomain.com
```

Include the protocol (`https` or `http`), and leave out any trailing slash or path. Separate several addresses with commas.

If you see `403 Forbidden` behind a proxy, check that `URLS` exactly matches the address in your browser.

## Troubleshooting

Check the MyTrackz container logs:

```bash
docker logs -f yamtrack
```

Check the Redis container logs:

```bash
docker logs -f yamtrack-redis
```
