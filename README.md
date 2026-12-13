# ayame

Feeds as code, read in your favorite RSS app.

A headless, self-hosted RSS reader that provides only the Fever API. There is no web UI at all: use your favorite RSS app, as long as it supports the Fever API.

All your subscriptions live in one YAML file, which you can keep in git.

"ayame" is Japanese for iris, a flower named after Iris, the messenger goddess.

## Why

Most RSS apps make subscribing a single tap, and unsubscribing a chore: open the feed, find the menu, confirm, repeat. Feeds you added on a whim pile up unread, and the app becomes something you avoid opening.

ayame keeps your subscriptions in one YAML file instead. Pruning ten feeds is deleting ten lines. Keep the file in git if you like, and every change becomes a commit you can review or revert.

ayame is only a backend: it fetches your feeds and serves them to the app you already like, with no web UI of its own. Switch apps anytime; your subscriptions stay where they are.

## Features

- Dynamic OPML subscriptions, with exclusions
- Keyword rules to mark items as read or hide them
- OPML import and export

Built with Python, SQLite and Docker. It runs as a single container with a single database file.

## Limitations

- Feeds cannot be added or removed from your RSS app: edit the YAML file and restart
- Requires an RSS app that supports the Fever API (no Google Reader API)
- Single user only

## Getting started

Create the `config` directory with two files: `config.yaml` for settings and `feeds.yaml` for your subscriptions. Then add your feeds to `feeds.yaml`:

```sh
mkdir config
cp config.example.yaml config/config.yaml
cp feeds.example.yaml config/feeds.yaml
```

Every setting in `config.yaml` is commented out and shows its default, so ayame runs with the defaults as copied. To change one, remove the leading `#` from its line and from its section line (e.g. `#crawl:`).

Credentials are passed as environment variables, so neither file holds secrets. Put them in a `.env` file next to `compose.yaml` (or export them in your shell):

```sh
AYAME_EMAIL=you@example.com
AYAME_PASSWORD=change-me
```

Then start it:

```sh
docker compose up -d --build
```

Restart after changing either file.

```sh
docker compose restart
```

`compose.yaml` publishes the port on `127.0.0.1` only, so ayame cannot be reached from outside the host. Before you open it to the internet, read [Exposing ayame to the internet](#exposing-ayame-to-the-internet).

To change the host port, the log size or other settings of `compose.yaml`, put them in a `compose.override.yaml` next to it. `docker compose` reads it together with `compose.yaml`, and git ignores it. A list such as `ports` is added to the one in `compose.yaml` unless you mark it with `!override` (Docker Compose 2.24 or later):

```yaml
services:
  ayame:
    ports: !override
      - "127.0.0.1:8081:8080"
    logging:
      options:
        max-size: "100m"
        max-file: "10"
```

## Configuration

The configuration is split into two files in the same directory:

- `config.yaml`: settings such as `crawl` and `retention`. See `config.example.yaml` for all options and their defaults. Write only the ones you change: a setting you leave out (or commented out) takes the default of the version you run, so a later version can change it.
- `feeds.yaml`: your subscriptions (`directories`, `ungrouped`) and keyword `rules`. See `feeds.example.yaml`.

A long list of feeds does not bury the settings, and each change in git is either about your subscriptions or about the settings. `feeds.yaml` looks like this:

```yaml
directories:
  Tech:
    - https://a.example.com/feed
    - url: https://e.example.com/feed # a mapping when you set a title
      title: Blog E # defaults to the feed's own title
  Shared:
    - opml: https://c.example.com/subscriptions.opml # a dynamic OPML
      exclude: # feeds in this OPML not to subscribe to (optional)
        - https://d.example.com/feed
    - https://f.example.com/feed # a feed of your own, next to the OPML
ungrouped: # feeds and dynamic OPML without a directory
  - https://b.example.com/feed
```

A dynamic OPML is fetched at every crawl and mirrored: its feeds are put in the directory it is written in, and feeds removed from it are unsubscribed, unless you also wrote them yourself in `directories` or `ungrouped`. A feed in two dynamic OPML takes the directory and title of the one written first (`directories` from the top, then `ungrouped`); a feed you wrote yourself always takes yours. Starred items of an unsubscribed feed are not deleted but moved to a special feed named `archived` (`archive.feed_title`), whether the feed left the OPML or you removed it from `feeds.yaml`.

### Feeds on a private network

ayame fetches only from public addresses. A feed, a dynamic OPML, a redirect or a favicon at a loopback or private address (`127.0.0.1`, `192.168.x.x`, a host name in your LAN or Docker network...) is refused and logged as `not a public address`. This keeps a dynamic OPML, or a site you subscribe to, from pointing ayame at services inside your network.

To subscribe to feeds on your own network, such as a local RSS-Bridge or RSSHub, turn the check off in `config.yaml`. It is off for every URL, not only for the feeds you wrote yourself:

```yaml
crawl:
  allow_private_addresses: true
```

### Rules

Rules are written in `feeds.yaml`, next to the feeds they refer to. Each rule has three keys, all required: what to do (`action`), to which feeds (`scope`), and to which items (`match`).

```yaml
rules:
  - action: read # mark new items as read
    scope: {directory: Tech} # or: all, {directory: [Tech, News]}, {feed: https://a.example.com/feed}
    match: {title: [Sale]}
  - action: read
    scope: {directory: [News, Web News]}
    match: all # every item
  - action: hide # never return them from the Fever API
    scope: all
    match:
      title: [PR]
      url: [/sponsored/]
```

- `match` is either `all` or keywords for `title`, `url` or both. An item matches when its title contains any of the title keywords, or its URL any of the url keywords, ignoring case and full-width/half-width differences (NFKC).
- `read` applies only when an item first arrives, so items you mark unread stay unread, and a new rule does not touch items already stored.
- `hide` is computed again for every item at startup and after each crawl, so removing a rule shows its items again. Hidden items are left unread, so they come back as unread. Starred items are never hidden.
- `match: all` is only for `read`. To drop a whole feed, exclude it from its dynamic OPML or remove it from `feeds.yaml`: it is then not fetched at all.

## Exposing ayame to the internet

Fever API authentication only sends an MD5 of your email and password on every request. If you expose ayame to the internet, always put an HTTPS reverse proxy in front of it. `compose.yaml` publishes the port on `127.0.0.1` only, so ayame cannot be reached directly from outside the host. For example, with Caddy on the same host:

```
rss.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

A failed login is logged as `fever auth failed` with the `client` address, which tools such as fail2ban can act on. Behind a reverse proxy, that address is taken from `X-Forwarded-For`, but only when the request comes from a proxy listed in `server.forwarded_allow_ips` (`127.0.0.1,::1` by default). In Docker, the proxy on the host usually reaches ayame from another address, such as the gateway of the Docker network: if `client` shows the same address for every request, add that address (or its network, e.g. `172.16.0.0/12`) to the list.

ayame itself does not limit failed logins: anyone who can reach it can try any number of keys, and each attempt makes it read a request body of up to `server.max_body_bytes` and write a log line. If you expose ayame to the internet, also block clients that keep failing, with fail2ban on that log line or with the rate limiting of your reverse proxy. Limit failures rather than all requests if you can, or allow generous bursts: an RSS app sends many requests in a short time when it syncs.

## Client setup

In your RSS app, add a Fever account with:

- Server: `https://rss.example.com/fever/`, where `rss.example.com` is the host name of your reverse proxy. `/fever` without the trailing slash works too
- Email and password: the values of `AYAME_EMAIL` and `AYAME_PASSWORD`

Apps may label the fields differently. Tested with Reeder Classic.

## OPML

Convert an OPML file exported from another reader into YAML for `feeds.yaml`. Your files are not modified, so review the output and paste it into `config/feeds.yaml`.

```sh
docker compose run --rm -T ayame import-opml /dev/stdin < subscriptions.opml
```

Each feed keeps its title from the OPML. With `--no-titles`, the titles are dropped and each feed is written as its URL alone, so feeds get their own titles. Names you gave feeds in your previous reader are lost.

```sh
docker compose run --rm -T ayame import-opml --no-titles /dev/stdin < subscriptions.opml
```

If you are starting from scratch, write the output to `config/feeds.yaml` directly. This overwrites the file:

```sh
docker compose run --rm -T ayame import-opml /dev/stdin < subscriptions.opml > config/feeds.yaml
```

Export your subscriptions as OPML:

```sh
docker compose exec ayame ayame export-opml > subscriptions.opml
```

## Logs

Logs are written to stdout as JSON, one object per line. Each crawl logs `crawl started` and `crawl finished`, the latter with counts of fetched, not modified and failed feeds, new items and deleted items.

Only the first 1000 entries of a feed are read at a fetch, and the HTML of an item is cut at 1 MiB of characters. A feed over either limit logs `feed is over the limits: not all of it is stored` at every crawl, with the number of entries not read (`entries_not_read`) and cut (`entries_cut`).

A crawl that is due while the previous one is still running is skipped, and logged as `crawl skipped`. After `crawl.max_skipped_runs` skipped crawls in a row (3 by default), the running crawl is taken for stuck: ayame logs `scheduler stopped` and exits, and Docker restarts it. If your schedule is short and a crawl of all your feeds takes several times as long, raise that setting, or set it to 0 to never exit.

With `log.level: DEBUG` in `config.yaml`, each feed also logs `feed crawled`: its status, whether the request sent `If-None-Match` / `If-Modified-Since` (`sent_etag`, `sent_last_modified`), whether a fetched response carried `ETag` / `Last-Modified` (`got_etag`, `got_last_modified`), the URL after redirects (`final_url`) and the time taken (`seconds`).

```sh
docker compose logs -f ayame
```

Log rotation is configured with `logging` in `compose.yaml` (3 files of 10 MB).

## Development

To run ayame outside Docker, set `database.path` in `config/config.yaml` to a writable path, such as `data/ayame.db`. `feeds.yaml` is read from the directory of the file given to `--config`.

```sh
uv sync
uv run pytest
AYAME_EMAIL=you@example.com AYAME_PASSWORD=change-me uv run ayame --config config/config.yaml serve
```

Run ruff (import sorting and the formatter) before committing. Its settings are in `[tool.ruff]` of `pyproject.toml`.

```sh
uv run ruff check --fix .
uv run ruff format .
```

## License

MIT
