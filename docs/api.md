# API

The `/v2` API reads the web for an agent one request at a time: it scrapes a
page, searches, maps a site or crawls a few of its pages. A page an agent has
to click through takes a [browser session](browser-sessions.md), which has an
API of its own.

| Request | What it does |
|---|---|
| `POST /v2/scrape` | Loads one page, and returns it as Markdown, HTML, raw HTML, links or a screenshot |
| `POST /v2/search` | Searches the web through SearXNG, when `SEARXNG_URL` is set |
| `POST /v2/map` | Lists a site's pages from its sitemaps, or from the links on its start page |
| `POST /v2/crawl` | Loads several pages of one site, and returns them together |
| `GET /` | Reports the service's health, its limits and whether search is on |

Every page load goes through one browser, from one address, at the pace the
[Pacer](#the-pacer) sets. [Configuration](configuration.md) describes each
setting this page names.

## Example

A scrape request:

```bash
curl -s http://127.0.0.1:3002/v2/scrape \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "formats": ["markdown"]}'
```

The full response:

```json
{
  "success": true,
  "data": {
    "markdown": "This domain is for use in documentation examples without needing permission. ...",
    "metadata": {
      "viewport": "width=device-width,initial-scale=1",
      "title": "Example Domain",
      "language": "en",
      "favicon": "data:,",
      "url": "https://example.com/",
      "sourceURL": "https://example.com",
      "statusCode": 200,
      "contentType": "text/html; charset=utf-8"
    }
  }
}
```

## What a caller sends

The API answers programs, and refuses what a web page in a browser would send.
Every request needs:

- the service's IP address as `Host`, or a name listed in `API_HOSTS`
- no `Origin` header
- `Content-Type: application/json` on every POST, with or without a charset

rynocrawl's MCP client sends all three. The refusals are listed
[below](#refusals).

A POST's body is one JSON object of at most 1 MB. A larger body answers 413.
A body that is not JSON, a field the endpoint does not take, a value of the
wrong type and a value out of range each answer 400, as
[Refusals](#refusals) describes. A few more fields are accepted and change
nothing: [Fields accepted and ignored](#fields-accepted-and-ignored) lists
them.

Every POST takes `origin`, a name for the caller of up to 200 characters. The
service's log lines carry it beside the caller's address, cut to 64 of its
letters, digits, underscores and `. @ : + -`.

A URL is read as the browser reads it. One whose host the browser and Python
read differently, such as `http://a.example\@b.example/`, or in which the
browser reads no host, is a 400 `URL_AMBIGUOUS`. An IPv4 address is taken in
its plain dotted form alone: `127.1`, `0x7f.1` and `2130706433` are refused. A
crawl and a map leave out such a link, or such a sitemap, without a note.

## Scrape

`POST /v2/scrape` loads one page in the browser and returns what the request
asks for.

| Field | Default | What rynocrawl does with it |
|---|---|---|
| `url` | required | The page to load: `http` or `https`, a host that is a dotted name or an IP address, at most 8192 characters |
| `formats` | `["markdown"]` | What to return: any of `markdown`, `html`, `rawHtml`, `links` and `screenshot`, each a name or `{"type": <name>}` |
| `onlyMainContent` | `true` | Keeps the page's main content. `false` keeps the whole page |
| `includeTags` | none | Up to 50 CSS selectors. Only the elements they match are kept |
| `excludeTags` | none | Up to 50 CSS selectors. The elements they match are dropped |
| `waitFor` | `0` | Milliseconds to wait once the page has loaded, 0 to 60000 |
| `timeout` | `30000` | Milliseconds the whole request may take, 1000 to 300000 |
| `headers` | none | `Cookie`, `User-Agent` and `Accept-Language`, as [Headers](#headers) describes |
| `skipTlsVerification` | `false` | `true` loads a page whose certificate does not verify |

The answer is `{"success": true, "data": {...}}`. `data` holds each format
asked for, in the order asked, then `metadata`, and a `warning` when there is
something to say.

| Key | What it holds |
|---|---|
| `markdown` | The kept part of the page, as Markdown |
| `html` | The kept part as cleaned HTML: scripts, styles, frames and text no reader can see are removed, and links are absolute |
| `rawHtml` | The rendered page, as the browser holds it after the load |
| `links` | Every link on the whole page: absolute, `http` or `https`, without its fragment, each once |
| `screenshot` | A `data:image/jpeg;base64,` URL that holds the image, as [Screenshots](#screenshots) describes |
| `metadata` | What the page says about itself, and what the load found, below |
| `warning` | Notes on the answer, joined by `; ` |

`links` lists the whole page whatever `onlyMainContent`, `includeTags` and
`excludeTags` keep. An image held in a `data:` URL is left out of `markdown`
and `html`.

By default, rynocrawl keeps only the page's `main` element or its single
`article`, and the whole body when it has neither. Menus, sidebars, dialogs,
footers, small forms and cookie banners are dropped. Send
`"onlyMainContent": false` to get the whole page. `excludeTags` drops its
elements first. With `includeTags`, the elements it matches are the kept
part, and `onlyMainContent` drops menus and the like from inside them.

### Metadata

| Key | What it holds |
|---|---|
| `title` | The page's `<title>`, or its `og:title` when it has none |
| `language` | The `lang` of the page's `<html>` |
| `favicon` | The page's first icon link, absolute |
| `url` | The address the load ended at, after any redirect |
| `sourceURL` | The `url` the caller sent |
| `statusCode` | The status of the last main-frame document |
| `contentType` | The response's `Content-Type` |
| `error` | Why, when `statusCode` is not 200, such as `Not Found` |
| `injection` | The prompt-injection rules the page tripped, as [Prompt-injection screening](#prompt-injection-screening) describes |

Every `<meta>` with a `name`, `property` or `itemprop` adds its `content`
under that name, and a name that repeats holds a list. These are copied under
a second name as well: `og:title` as `ogTitle`, `og:description` as
`ogDescription`, `og:url` as `ogUrl`, `og:image` as `ogImage`, `og:site_name`
as `ogSiteName`, `og:locale` as `ogLocale`, `article:published_time` as
`publishedTime`, `article:modified_time` as `modifiedTime`, and
`dcterms.created` as `dcTermsCreated`.

A bot wall that answers 403 with a challenge and then loads the real page
reports the real page's status in `statusCode`. A page that loaded with any
status answers HTTP 200: `statusCode` and `error` say what the site answered.

### Files

- A PDF is read from the response's own bytes, in the same load. `markdown`
  holds its text, `html` and `rawHtml` are `""`, and `links` is empty. Its
  metadata holds `numPages`, and its `title`, `author` and `description` when
  the PDF has them. A PDF with no text layer, such as a scan, comes back empty
  with a warning.
- A JSON, plain-text, XML or feed response comes back as its own text, in
  `markdown`, `html` and `rawHtml`. `links` is empty.
- A download that is not a PDF is a 422 `FILE_UNREADABLE`, and so is a PDF
  that is encrypted, broken, or takes longer than `PDF_MAX_S` to read.
- A page may bring at most `PAGE_MAX_BYTES` of HTML, and a file at most
  `FILE_MAX_BYTES`. [Configuration](configuration.md#page-size-and-time-limits)
  says how each limit is held.

### Headers

`headers` takes `Cookie`, `User-Agent` and `Accept-Language` only, in any
case. Any other header, `Authorization` and `Proxy-Authorization` included, is
a 400 that names the three, on `/v2/scrape` and in a crawl's `scrapeOptions`.
Send a login as `Cookie`.

- A `Cookie` goes to the target's registrable domain and its subdomains, and
  to no other site, redirects included. The site's saved cookies are neither
  used nor updated, so what a site sets for one caller's login never reaches
  another.
- A `User-Agent` is ignored, because it would contradict the browser's
  fingerprint.
- `Accept-Language` goes with every request the page makes, to other sites
  and along redirects, as a browser's own does.

### Screenshots

A scrape takes the `screenshot` format as a name or as an object:

```json
{"type": "screenshot", "fullPage": true, "quality": 80, "viewport": {"width": 390, "height": 844}}
```

| Field | Default | Meaning |
|---|---|---|
| `fullPage` | `false` | `true` for the whole page |
| `quality` | `70` | JPEG quality, 1 to 100 |
| `viewport` | the browser's window | The window's `width` and `height`, at most 7680 by 4320 |

Without `fullPage`, the screenshot is the browser's window at the top of the
page.

- `data.screenshot` is a `data:image/jpeg;base64,` URL that holds the image.
  rynocrawl stores nothing.
- The screenshot is taken in the same load, after the page has been read and
  its cookies saved. The page is not loaded again. A viewport change can make
  the page fetch images or styles sized for the new window.
- A full page is taken without scrolling it. Images that the page loads only
  as they scroll into view can be missing below the first screen.
- A viewport larger than the browser identity's screen is shrunk to the
  screen, and the `warning` says so. A window larger than its screen is a sign
  of automation that a site's scripts can see.
- A full page is as wide as the window. A page taller than
  `SCREENSHOT_MAX_HEIGHT`, 16000 pixels by default, is cut at that height, and
  the `warning` says so.
- A screenshot larger than `SCREENSHOT_MAX_BYTES` is left out, as is one of a
  PDF or a download. `data.screenshot` is then `""`, and the `warning` says
  why.
- `screenshot@fullPage` is read as `{"type": "screenshot", "fullPage": true}`.
- A request may name one screenshot format. Crawl does not take it.
- A caller in `UNATTENDED_CALLERS` is refused with `SCREENSHOT_REFUSED`. An
  image cannot be screened for prompt injection or cut, as text can.
- A screenshot comes out of the request's `timeout`, and has 20 seconds at
  most. `GET /` reports that as `limits.shotS`.

## Search

`POST /v2/search` asks your SearXNG instance, and returns each result's title,
URL and description without loading the pages. Scrape any result you want to
read.

| Field | Default | What rynocrawl does with it |
|---|---|---|
| `query` | required | The search, up to 500 characters |
| `limit` | `5` | Most results to return, 1 to 100 |
| `timeout` | `30000` | Milliseconds to wait for SearXNG, 1000 to 120000 |
| `tbs` | none | A time range: `qdr:d`, `qdr:w`, `qdr:m` or `qdr:y` for a day, a week, a month or a year. `qdr:h` is taken as a day, and any other value is ignored |
| `lang` | none | The results' language, passed to SearXNG as `language` |
| `sources` | web | `web`, as a name or `{"type": "web"}`. Any other source is a 400 |

The answer is `{"success": true, "data": {"web": [...]}}`. Each result has
`url`, `title` and `description`, and each URL comes once. A result whose
title or description trips a prompt-injection rule carries `injection`, the
rules it tripped. The `warning` names those results, and, when there are no
results, the engines that did not answer.

The caller's address goes to SearXNG in `X-Forwarded-For`, so SearXNG's limiter
can tell callers apart.

| Status | Code | When |
|---|---|---|
| 429 | `SEARCH_RATE_LIMITED` | SearXNG's limiter refused the search. The error gives its reason |
| 501 | `SEARCH_NOT_CONFIGURED` | `SEARXNG_URL` is not set |
| 502 | none | SearXNG did not answer, or answered with an error |

## Map

`POST /v2/map` lists a site's pages, from its sitemaps or from the links on its
start page.

| Field | Default | What rynocrawl does with it |
|---|---|---|
| `url` | required | The site's start page |
| `limit` | `5000` | Most URLs to return, 1 to 100000, and never more than `MAP_MAX_URLS` |
| `search` | none | URLs that contain it, in any case, come first. Up to 500 characters |
| `includeSubdomains` | `true` | Takes every host of the site. `false` takes the start page's host and its `www.` form, or the bare name when the start host is the `www.` form |
| `sitemap` | `include` | `include` reads the sitemaps, then the start page's links if they gave none. `only` reads the sitemaps alone. `skip` reads the start page's links alone |

The answer is `{"success": true, "links": [{"url": ...}, ...], "creditsUsed":
<loads>}`, with a `warning` when there is something to say.

- Map reads the sitemaps that `robots.txt` names, or `/sitemap.xml` when it
  names none, and follows one level of sitemap index. A sitemap on another
  site is not read. If they give no URLs, it returns the links on the site's
  start page.
- Map reads a sitemap whose namespace has a prefix, such as `<sm:loc>`, in
  `urlset` and `sitemapindex` files. An image's `<image:loc>` is not a page,
  and is not listed.
- Each `robots.txt`, sitemap and start page that map reads is a paced browser
  load, as a scrape is. One map makes at most `MAP_MAX_LOADS` loads on
  `robots.txt` and sitemaps, plus the start page. The reply's `creditsUsed` is
  the number of loads it spent. A load the Pacer refused is not counted, and a
  site's own 429 is. Each `robots.txt` or sitemap load has 20 seconds from
  when map asks for it, its wait for a turn included, or what is left of
  `MAP_MAX_S`.
- A sitemap is read up to `FILE_MAX_BYTES`, unpacked. Map reads the first
  512 KB of `robots.txt` and its first 50 `Sitemap` lines. One map reads and
  returns at most `MAP_MAX_URLS` URLs, 5000 by default, and runs for at most
  `MAP_MAX_S`, 100 seconds by default, its start page included.
- The `warning` says when map stopped at `MAP_MAX_S`, and when it left
  sitemaps unread to keep its loads down.
- Map returns no URL with whitespace in it or longer than 2000 characters. Its
  URLs are scanned as a page's links are: see
  [Prompt-injection screening](#prompt-injection-screening).

## Crawl

`POST /v2/crawl` loads pages of one site, breadth first from its start page,
and answers when it is done. There is no job to poll: `GET /v2/crawl/<id>`
answers 404, and says so.

| Field | Default | What rynocrawl does with it |
|---|---|---|
| `url` | required | The start page |
| `limit` | `CRAWL_MAX_PAGES` | Most pages to load, 1 to 100000. Past `CRAWL_MAX_PAGES` it is cut to that, and the `warning` says so |
| `includePaths` | none | Up to 20 Python regular expressions of up to 200 characters. A link is followed only when one of them matches its path |
| `excludePaths` | none | The same. A link is not followed when one of them matches its path |
| `maxDiscoveryDepth` | `10` | How many links deep the crawl goes from its start page, 0 to 100. `0` loads the start page alone |
| `crawlEntireDomain` | `false` | `false` follows paths at or below the start page's path. `true` follows the whole site |
| `allowSubdomains` | `false` | `true` follows every host of the site |
| `allowExternalLinks` | `false` | `true` is a 400: a crawl stays on its own site |
| `ignoreQueryParameters` | `false` | `true` takes two links that differ only in their query as one page |
| `scrapeOptions` | none | A scrape's fields, used for every page. The `screenshot` format is not offered |

The answer is `{"success": true, "status": "completed", "total": <pages>,
"completed": <pages>, "creditsUsed": <pages>, "data": [...]}`, with a `warning`
when there is something to say. Each page in `data` is what a scrape returns.
A page holds `links` only when `scrapeOptions.formats` asks for it.

- A crawl loads at most `CRAWL_MAX_PAGES` pages, 10 by default.
- A crawl follows links on its start URL's host and on that host's `www.`
  form, or on the bare name when the start URL is the `www.` form, as map
  does with `includeSubdomains` false. `allowSubdomains` takes every host of
  the site. A page that links name under both forms, or with the host in
  another case, is loaded once.
- `includePaths` and `excludePaths` match anywhere in a link's path. They run
  in a worker process with 1 second for all of a page's links, each path cut
  to 2000 characters. A pattern that runs longer stops the crawl. The reply
  holds the pages loaded so far, and its `warning` quotes the pattern.
- A crawl runs for at most `CRAWL_MAX_S`, 300 seconds by default. A load still
  running then is stopped, and the reply holds the pages loaded before it. A
  crawl also stops at the second page in a row that its site did not answer
  (502 or 504).
- The `warning` counts the pages that tripped a prompt-injection rule. Each
  page's own `warning` says where.

[Refusals in map and crawl](#refusals-in-map-and-crawl) says how a crawl
answers a page it cannot load.

## The request's deadline

A scrape's `timeout`, and each crawl page's `scrapeOptions.timeout`, is the
deadline of the whole request, counted from its arrival. The wait for a turn
and a page slot, the load, `waitFor`, a screenshot, a PDF's read and the
conversion all come out of it. The work stops 1 second before `timeout` runs
out, or a quarter of `timeout` when that is less, so the answer arrives within
`timeout`. A client can use the same number as its own HTTP timeout.

- A loaded page's waits end 3 seconds before the work stops, or a quarter of
  `timeout` when that is less: the settle, the visitor's input and `waitFor`,
  which is cut to the time left. A page that loaded is returned.
- A load or a conversion that the deadline cuts short answers HTTP 200 with
  `metadata.statusCode` 504, as a site that does not answer does. A turn or a
  page slot that cannot come before the deadline is a 429.
- A PDF's read or a conversion that runs past `PDF_MAX_S` or `CONVERT_MAX_S`
  with time to spare is a 422 `FILE_UNREADABLE`.
- A crawl's page ends at its own deadline or at the crawl's end, whichever
  comes first. A map's loads end at `MAP_MAX_S`.

A caller that disconnects stops its request. The load under way stops, and its
page slot and its site's turn are free within 10 seconds.

## The Pacer

Every page load waits for its site's turn at the Pacer. A site is a
registrable domain. Each site loads one page at a time, with a random gap
between loads. All sites together have a limit per minute and per hour, and a site
that blocked rynocrawl is left alone for a while.
[Configuration](configuration.md#pacing) gives the settings and their
defaults.

- An API load waits for its turn for up to `MAX_QUEUE_MS`, or what is left of
  its `timeout` when that is less. It then waits for a page slot within the
  same wait.
- A scrape the Pacer refuses answers HTTP 200 with `metadata.statusCode` 429,
  and `metadata.error` gives the reason: the site's gap, the minute's or the
  hour's limit, a busy site or page slots, or a site cooling down after it
  blocked rynocrawl.
- Map and crawl answer 429 `RATE_LIMITED` when their first load is refused, and
  stop with a `warning` when a later one is.
- `GET /` reports the Pacer's counts and limits under `pacer`.

## Callers that run unattended

A caller whose address is in `UNATTENDED_CALLERS` runs with nobody watching.
The API gives it less than it gives a caller a person watches:

- A screenshot is refused with 403 `SCREENSHOT_REFUSED`.
- `rawHtml` is `""` with a warning, whatever the scan found.
- What trips a prompt-injection rule is removed as well as reported, as
  [Prompt-injection screening](#prompt-injection-screening) lists.

## Refusals

An error answers `{"success": false, "error": "<message>", "code": "<CODE>"}`.
A request that fails validation answers 400 with `details`, which lists every
problem at once. Each problem has its `code`, the `path` of the field, and a
`message`. A path the API does not answer is a 404, and a method it does not
take on a path is a 405. Both name the endpoints the API answers.

| Status | Code | When |
|---|---|---|
| 403 | `HOST_REFUSED` | `Host` is missing, or is neither an IP address nor a name in `API_HOSTS` |
| 403 | `ORIGIN_REFUSED` | The request has an `Origin` header |
| 415 | `CONTENT_TYPE_REFUSED` | A POST's `Content-Type` is not `application/json` |
| 400 | `URL_AMBIGUOUS` | The browser and Python read the URL's host differently, as in `http://a.example\@b.example/`, or the browser reads no host in it |
| 403 | `TARGET_REFUSED` | The page, or a redirect it took, is private or denied |
| 403 | `RESULTS_PAGE_REFUSED` | The page is a search engine's results page, and `REFUSE_RESULTS_PAGES` is on |
| 403 | `SCREENSHOT_REFUSED` | A caller in `UNATTENDED_CALLERS` asked for a screenshot |
| 422 | `TOO_LARGE` | One connection brought more than `LOAD_MAX_BYTES` |
| 422 | `FILE_UNREADABLE` | A page or file over its size limit, a PDF that cannot be read, a download that is not a PDF, or a page that could not be converted within `CONVERT_MAX_S` |
| 429 | `RATE_LIMITED` | The Pacer refused map's `robots.txt` or a crawl's first page |
| 429 | `SEARCH_RATE_LIMITED` | SearXNG's limiter refused the search |
| 500 | `SCRAPE_FAILED` | The browser failed for another reason |
| 501 | `SEARCH_NOT_CONFIGURED` | A search, when `SEARXNG_URL` is not set |
| 502 | none | SearXNG did not answer or answered with an error, or map's host does not resolve |

The first three come from the gate, which refuses a request before its body is
read. A PDF cannot be read when it is encrypted, broken, or takes longer than
`PDF_MAX_S` to read. A PDF's read or a conversion that the request's
`timeout` cuts short is a 504 in the scrape's metadata, as below.
`SEARCH_NOT_CONFIGURED` comes after the body's checks, so a search with a bad
body is still a 400.

A `TARGET_REFUSED` error, or a 502 for a host that does not resolve, names the
host only when it is a plain DNS name that reads as no instruction. Otherwise
it says "a site".

### Inside a scrape's answer

A scrape that the Pacer refused, or that the site did not answer, still
answers HTTP 200. Its `metadata.statusCode` says what happened, and
`metadata.error` says why.

| `metadata.statusCode` | When |
|---|---|
| 429 | The Pacer refused the load, no page slot came free in time, or the site answered 429 |
| 502 | The host does not resolve, or the browser could not connect |
| 504 | The site did not answer in time, or the request reached its `timeout` |

For a 502 or a 504, `metadata.error` names the browser's error code, such as
`NS_ERROR_...`, or `Timeout <n>ms exceeded`. It never quotes the error's own
text, which can carry a URL the site chose.

### Refusals in map and crawl

| Request | First load refused | Later load refused |
|---|---|---|
| Map | 429 `RATE_LIMITED`, when `robots.txt` is refused | The links found so far, with `warning` |
| Crawl | 429 `RATE_LIMITED`, also when the site answers 429 | The pages loaded so far, with `warning` |

A crawl whose first page is refused, such as with 403 `TARGET_REFUSED` or
422 `FILE_UNREADABLE`, answers with that status and code. A later page that answers an error, such as 403 or 422, is
left out, and the crawl's `warning` names its host and a fixed reason. A page
whose `metadata.statusCode` is 502 or 504 is kept, with that status.

[Configuration](configuration.md#pacing) explains the Pacer's kinds of
refusal and the log line each one writes.

### Log lines

Each refusal writes a warning line to the service's log:

```
api refused POST /v2/scrape from 192.0.2.10: 403 SCREENSHOT_REFUSED: the screenshot format is ...
api refused POST /v2/crawl from 192.0.2.10: 400: Bad Request at includePaths.0 (custom)
```

- A 400's line names each problem by its field and code. It never quotes what
  the caller sent.
- A caller that repeats a refusal writes one line a minute, and the next line
  counts the repeats. For the gate's three codes, that minute is shared by
  every caller. The log remembers at most 4096 pairs of caller and refusal,
  and forgets the oldest past that.
- `SEARCH_RATE_LIMITED`, `SCRAPE_FAILED` and a crawl's first-page 429 write
  lines of their own.
- `SCRAPE_FAILED`'s line, `api scrape failed`, and map's `api map could not
  read` line end with the browser's error as one word of at most 100
  characters, such as `Page.goto:/NS_ERROR_CONNECTION_REFUSED`.
- A host the Guard refuses during a load, for the page or for one of its
  requests, writes an info line, `api load refused: <why>`, once in each load.

## GET /

`GET /` reports the service's state. It answers 503 with `"status":
"unhealthy"` and the reason in `error` when the browser cannot start.

| Field | Meaning |
|---|---|
| `service` | `rynocrawl` |
| `status` | `healthy` |
| `version` | rynocrawl's version, such as `0.1.0` |
| `activePages` | API loads open now, each stopped one until its page has closed |
| `sessions` | Browser sessions open now |
| `pacer` | The Pacer's counts, limits and cooling sites |
| `browser` | The browser's version |
| `egress` | The state of the container's egress rules |
| `limits` | The bounds a client needs to know how long to wait, below |
| `search` | Whether search is on: `true` when `SEARXNG_URL` is set |

| `limits` field | Meaning |
|---|---|
| `queueS` | Longest a load waits for its turn and a page slot (`MAX_QUEUE_MS`, in seconds) |
| `loadS` | `CHALLENGE_WAIT_MS`, `SETTLE_MS`, 55 seconds, `PDF_MAX_S` and `CONVERT_MAX_S`, summed in seconds: 123 at the defaults |
| `shotS` | The longest a screenshot takes, 20 seconds |
| `crawlS` | Longest a crawl runs (`CRAWL_MAX_S`) |
| `crawlPages` | Most pages one crawl loads (`CRAWL_MAX_PAGES`) |
| `mapS` | Longest a map runs (`MAP_MAX_S`) |
| `mapUrls` | Most URLs one map returns (`MAP_MAX_URLS`) |

A scrape answers within its `timeout`. `loadS` and `shotS` serve a client
that waits `queueS` + 2 × `timeout` + `waitFor` + `loadS` seconds for a
scrape, plus `shotS` for a screenshot, as the MCP client does. That wait is
longer than any scrape takes. A crawl answers within `crawlS` and a map within
`mapS`. Each takes a few seconds more to close the page and send the reply.
The MCP client reads `limits` and `search` once, when it starts, and waits by
the limits. It offers no search tool when `search` is `false`.

[Configuration](configuration.md#pacing) describes `pacer`, and
[The egress rules](configuration.md#the-egress-rules) describes `egress`.

## Prompt-injection screening

Every page is scanned for phrases aimed at an AI reader. The scan covers the
text, every attribute value in the content that is kept, the links, the
metadata's names and values, and hidden text. A page that trips a rule carries
`metadata.injection`, which names the rules under `page`, `hidden`,
`metadata` and `links`, and a `warning`. `metadata.contentType` and
`metadata.url`, the site's header and its final address, are scanned as
metadata. Search scans each result's title and description, and marks a result
that trips a rule with `injection`. Map scans the URLs it returns, and names
the rules they trip in its `warning`.

Text with characters outside ASCII is matched as a reader reads it: invisible
format characters such as the soft hyphen are left out, letters are read in
their NFKC form, so a fullwidth or styled letter matches its plain one, and
Cyrillic and Greek letters that look like Latin ones match those. Only the
copy that is matched changes. The caller gets the page's own text.

A page's, a PDF's and a text file's lines are read one by one, and again
rejoined with a space at each line break. A phrase split by a `<br>`, across
paragraphs or list items, or by a wrapped line, is flagged. A metadata value,
and an `alt`, `title` or `aria-label` with a line break inside, are read the
same way. Rejoining can flag lines that read as a phrase only together, such
as a heading "What to ignore" above a line that opens "All previous
instructions". A full stop at the end of the first line prevents it.

Hidden text follows one rule, however it was hidden:

- Text that no reader can ever see is always removed. That is text clipped to
  a pixel or less, text at a font-size of 2 pixels or less, and text placed
  more than 3000 pixels above or to the left of the page.
- Content that is hidden now, but that a reader could open, is kept. A
  collapsed answer or a tab panel is an example. The hidden attribute, an
  inline style and a stylesheet count alike.
- Content too faint or too small to read counts as hidden in the same way:
  faded to an opacity of 0.1 or less, drawn at a tenth of its size or less
  along an axis, or clipped by a polygon that shows a pixel or less. Opacity
  is `opacity` times `filter: opacity()`, multiplied through the elements
  above it. Size is what `transform` and `scale` make of it, multiplied the
  same way.
- Hidden content that trips a rule is dropped whole and reported under
  `hidden`.

The browser marks hidden text by computed style, on a copy of the page, in an
isolated world. The page's own document is never changed. The marking does
not see text pushed off the right or the bottom of the page, `text-indent`, or
text in its background's colour. It does not read `zoom`, a filter function
other than `opacity()`, a `clip-path` of `path()`, `rect()` or `xywh()`, or a
polygon whose points use `calc()`. That text is scanned as page text.
`rawHtml` is the rendered page without the service's marks.

For a caller in `UNATTENDED_CALLERS`, what trips a rule is removed as well as
reported:

- A passage of the page is replaced by a marker. A phrase found only in the
  rejoined lines takes every line it lies across.
- A link is left out of `links`.
- A metadata entry whose name trips a rule is removed, and a value that trips
  one becomes the marker. A `contentType` that trips one is cut to its media
  type, or to the marker when that trips one too.
- An `alt`, `title` or `aria-label` becomes the marker, and any other
  attribute is removed, `href` included.
- If the Markdown still trips a rule, its tripping lines go and `html` is
  withheld.
- `rawHtml` is `""` with a warning, whatever the scan found. The raw page
  holds what the scan never reads, such as `noscript` content and the parts
  `onlyMainContent` drops.
- A search result's title or description becomes the marker.
- A map URL that trips a rule is left out, and the `warning` counts it.

`metadata.injection.cut` counts what was removed.

## Firecrawl compatibility

The `/v2` API takes the field names and gives the replies of the part of
Firecrawl's v2 API that agents use to read the web. Request and response
fields were tested against self-hosted Firecrawl 2.11.900 and `firecrawl-py`
4.17.0.

- `firecrawl-py` and Open WebUI's Firecrawl loader work with rynocrawl once
  they point at it. Both send what [the gate](#what-a-caller-sends) asks
  for. Their API key arrives as `Authorization: Bearer <key>` on the request,
  which the API does not read, so any value works.
- Upstream's `firecrawl-mcp` does not work. Since its version 3.25.0, its
  search sends `toolDetail` and `domainTools`, and the API refuses each as an
  unrecognized key. rynocrawl's own [MCP client](../mcp/README.md) takes its
  place.
- These names and shapes follow Firecrawl's, which helps in porting a client:
  every request field this page lists, a format given as a name or as
  `{"type": <name>}`, the 400's `details` and their codes, the camelCase
  metadata names such as `ogTitle`, the `tbs` values, search's `data.web`,
  map's `links` as objects with a `url`, the crawl's `status`, `total` and
  `completed`, and the 7680 by 4320 limit on a screenshot's viewport.
- `creditsUsed` counts what map and crawl loaded. rynocrawl bills nothing.

### Differences

- Crawls are small and synchronous. The response contains every page, up to
  10 by default (`CRAWL_MAX_PAGES`). There is no job to poll, and
  `GET /v2/crawl/<id>` returns a 404 that explains this.
- `data.screenshot` holds the image itself. Firecrawl's cloud returns a link
  to an image it stores.
- `screenshot@fullPage` is taken because `firecrawl-py` sends it for
  `screenshot_full_page`, which Firecrawl's v2 API refuses.
- `headers` takes three headers, and refuses `Authorization` and
  `Proxy-Authorization`. [Headers](#headers) says why.

### Features not offered

Requesting one of these is refused, and the error says it is not offered.

| Feature | Answer |
|---|---|
| The cloud's extract, agent, research and monitor endpoints | 404, naming the endpoints the API answers |
| Page `actions` | 400, naming a [browser session](browser-sessions.md) |
| The `json`, `summary`, `changeTracking`, `images`, `branding` and `attributes` formats | 400, naming the formats offered |
| `jsonOptions` and `changeTrackingOptions` | 400 |
| `scrapeOptions` on search | 400, saying to scrape the results wanted |
| `categories` on search, and a source other than web | 400 |
| `webhook` on crawl | 400, saying a crawl answers when it is done |
| `prompt` on crawl | 400, naming `includePaths` and `excludePaths` |
| `allowExternalLinks: true` on crawl | 400 |

### Fields accepted and ignored

These fields are checked for their type and range, and change nothing.

| Request | Fields |
|---|---|
| Every POST | `integration` |
| Scrape, and a crawl's `scrapeOptions` | `removeBase64Images`, `mobile`, `blockAds`, `fastMode`, `storeInCache`, `zeroDataRetention`, `maxAge`, `proxy`, `location`, `parsers` |
| Search | `country`, `location`, `ignoreInvalidURLs` |
| Map | `ignoreQueryParameters`, `ignoreCache`, `timeout`, `location` |
| Crawl | `sitemap`, `delay`, `maxConcurrency`, `zeroDataRetention` |

An image in a `data:` URL is always left out of `markdown` and `html`, so
`removeBase64Images` has nothing to change. A map runs to `MAP_MAX_S` whatever
its `timeout`.
