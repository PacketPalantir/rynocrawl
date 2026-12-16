# API

rynocrawl's API is compatible with the part of Firecrawl's v2 API that agents
use to read the web. Request and response fields were tested against
self-hosted Firecrawl 2.11.900 and `firecrawl-py` 4.17.0. The
[README](../README.md#api) lists the endpoints.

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

`firecrawl-py`, Open WebUI and rynocrawl's MCP client send all three. The
refusals are listed [below](#refusals).

## Differences from Firecrawl

- Crawls are small and synchronous. The response contains every page, up to
  10 by default (`CRAWL_MAX_PAGES`). There is no job to poll, and
  `GET /v2/crawl/<id>` returns a 404 that explains this.
- A crawl's `includePaths` and `excludePaths` are Python regular expressions.
  They run in a worker process with 1 second for all of a page's links, each
  path cut to 2000 characters. A pattern that runs longer stops the crawl. The
  reply holds the pages loaded so far, and its `warning` quotes the pattern.
- A crawl runs for at most `CRAWL_MAX_S`, 300 seconds by default. A load still
  running then is stopped, and the reply holds the pages loaded before it. A
  crawl also stops at the second page in a row that its site did not answer
  (502 or 504).
- Search returns each result's title, URL and description without loading the
  pages. Scrape any result you want to read.
- Map reads the sitemaps that `robots.txt` names, or `/sitemap.xml` when it
  names none, and follows one level of sitemap index. If they give no URLs, it
  returns the links on the site's start page.
- Each `robots.txt`, sitemap and start page that map reads is a paced browser
  load, as a scrape is. One map makes at most `MAP_MAX_LOADS` loads on
  `robots.txt` and sitemaps, plus the start page. The reply's `creditsUsed` is
  the number of loads it spent. A load the Pacer refused is not counted, and a
  site's own 429 is.
- A sitemap is read up to `FILE_MAX_BYTES`, unpacked. Map reads the first
  512 KB of `robots.txt` and its first 50 `Sitemap` lines. One map reads and
  returns at most `MAP_MAX_URLS` URLs, 5000 by default, and runs for at most
  `MAP_MAX_S`, 100 seconds by default, its start page included.
- Map returns no URL with whitespace in it or longer than 2000 characters. Its
  URLs are scanned as a page's links are: see
  [Prompt-injection screening](#prompt-injection-screening).
- By default, rynocrawl keeps only the page's `main` element or its single
  `article`. Menus, sidebars, small forms and cookie banners are dropped. Send
  `"onlyMainContent": false` to get the whole page.
- Hidden text and prompt injection are handled as
  [Prompt-injection screening](#prompt-injection-screening) describes.
- `metadata.statusCode` is the status of the last main-frame document. A bot
  wall that answers 403 with a challenge and then loads the real page reports
  the real page's status.
- `timeout` bounds the page's navigation and, for a file, its download. The
  whole load is stopped at a hard limit: twice `timeout`, plus `waitFor`,
  `CHALLENGE_WAIT_MS`, `SETTLE_MS`, 10 seconds and a 45-second margin. That is
  133 seconds at the defaults.
- A `User-Agent` in `headers` is ignored, because it would contradict the
  browser's fingerprint. A `Cookie`, `Authorization` or `Proxy-Authorization`
  in `headers` is sent, and the site's saved cookies are neither used nor
  updated, so what a site sets for one caller's login never reaches another.
- The following Firecrawl features are not implemented. Requesting one returns
  an error that names the alternative.
  - the cloud-only extract, agent, research and monitor endpoints
  - page `actions` (use a [browser session](browser-sessions.md))
  - `scrapeOptions` on search
  - the `summary`, `json` and `changeTracking` formats

## Screenshots

A scrape takes Firecrawl's `screenshot` format, as a name or as an object:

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
  Firecrawl's cloud returns a link to an image it stores. rynocrawl stores
  nothing.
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
  `firecrawl-py` sends it for `screenshot_full_page`, which Firecrawl's v2 API
  refuses.
- A request may name one screenshot format. Crawl does not take it.
- A caller in `UNATTENDED_CALLERS` is refused with `SCREENSHOT_REFUSED`. An
  image cannot be screened for prompt injection or cut, as text can.
- A screenshot adds up to 20 seconds to a load's hard limit. `GET /` reports
  it as `limits.shotS`.

## Refusals

An error answers `{"success": false, "error": "<message>", "code": "<CODE>"}`.
A request that fails validation answers 400 with `details`, which lists every
problem at once.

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
| 502 | none | Search could not reach SearXNG, or map's host does not resolve |

The first three come from the gate, which refuses a request before its body is
read. A PDF cannot be read when it is encrypted, broken, or takes longer than
`PDF_MAX_S` to read. `SEARCH_NOT_CONFIGURED` comes after the body's checks, so
a search with a bad body is still a 400.

Each refusal writes a warning line to the service's log:

```
api refused POST /v2/scrape from 192.0.2.10: 403 SCREENSHOT_REFUSED: the screenshot format is ...
api refused POST /v2/crawl from 192.0.2.10: 400: Bad Request at includePaths.0 (custom)
```

- A 400's line names each problem by its field and code. It never quotes what
  the caller sent.
- A caller that repeats a refusal writes one line a minute, and the next line
  counts the repeats. For the gate's three codes, that minute is shared by
  every caller.
- `SEARCH_RATE_LIMITED`, `SCRAPE_FAILED` and a crawl's first-page 429 write
  lines of their own.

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
| 504 | The site did not answer in time, or the load was stopped at its hard limit |

For a 502 or a 504, `metadata.error` names the browser's error code, such as
`NS_ERROR_...`, or `Timeout <n>ms exceeded`. It never quotes the error's own
text, which can carry a URL the site chose.

### Refusals in map and crawl

| Request | First load refused | Later load refused |
|---|---|---|
| Map | 429 `RATE_LIMITED`, when `robots.txt` is refused | The links found so far, with `warning` |
| Crawl | 429 `RATE_LIMITED`, also when the site answers 429 | The pages loaded so far, with `warning` |

A later page that answers an error, such as 403 or 422, is left out, and the
crawl's `warning` names its host and a fixed reason. A page whose
`metadata.statusCode` is 502 or 504 is kept, with that status.

[Configuration](configuration.md#pacing) explains the Pacer's kinds of
refusal and the log line each one writes.

## GET /

`GET /` reports the service's state. It answers 503 with `"status":
"unhealthy"` when the browser cannot start.

| Field | Meaning |
|---|---|
| `status` | `healthy` |
| `version` | rynocrawl's version, such as `0.1.0` |
| `activePages` | API loads open now |
| `sessions` | Browser sessions open now |
| `pacer` | The Pacer's counts, limits and cooling sites |
| `browser` | The browser's version |
| `egress` | The state of the container's egress rules |
| `limits` | The bounds a client needs to know how long to wait, below |
| `search` | Whether search is on: `true` when `SEARXNG_URL` is set |

| `limits` field | Meaning |
|---|---|
| `queueS` | Longest a load waits for its turn and a page slot (`MAX_QUEUE_MS`, in seconds) |
| `loadS` | What a load may take besides twice its `timeout` and its `waitFor`, a PDF's read and the conversion included |
| `shotS` | What a screenshot adds to a load, 20 seconds |
| `crawlS` | Longest a crawl runs (`CRAWL_MAX_S`) |
| `crawlPages` | Most pages one crawl loads (`CRAWL_MAX_PAGES`) |
| `mapS` | Longest a map runs (`MAP_MAX_S`) |
| `mapUrls` | Most URLs one map returns (`MAP_MAX_URLS`) |

A scrape answers within `queueS` + 2 × `timeout` + `waitFor` + `loadS`
seconds, plus `shotS` when it asks for a screenshot. A crawl answers within
`crawlS` and a map within `mapS`. Each takes a few seconds more to close the
page and send the reply. The MCP client reads `limits` and `search` once, when
it starts, and waits by the limits. It offers no search tool when `search` is
`false`.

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

Hidden text follows one rule, however it was hidden:

- Text that no reader can ever see is always removed. That is text clipped to
  a pixel or less, text at font-size 0, and text placed more than 3000 pixels
  above or to the left of the page.
- Content that is hidden now, but that a reader could open, is kept. A
  collapsed answer or a tab panel is an example. The hidden attribute, an
  inline style and a stylesheet count alike.
- Hidden content that trips a rule is dropped whole and reported under
  `hidden`.

The browser marks hidden text by computed style, on a copy of the page, in an
isolated world. The page's own document is never changed. The marking does
not see text pushed off the right or the bottom of the page, `text-indent`, or
text in its background's colour. That text is scanned as page text.
`rawHtml` is the rendered page without the service's marks.

For a caller in `UNATTENDED_CALLERS`, what trips a rule is removed as well as
reported:

- A passage of the page is replaced by a marker.
- A link is left out of `links`.
- A metadata entry whose name trips a rule is removed, and a value that trips
  one becomes the marker. A `contentType` that trips one is cut to its media
  type, or to the marker when that trips one too.
- An `alt`, `title` or `aria-label` becomes the marker, and any other
  attribute is removed, `href` included.
- If the Markdown still trips a rule, its tripping lines go and `html` is
  withheld. `rawHtml` is withheld, since it cannot be cut.
- A search result's title or description becomes the marker.
- A map URL that trips a rule is left out, and the `warning` counts it.

`metadata.injection.cut` counts what was removed.
