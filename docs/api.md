# API

The `/v2` API reads the web for an agent one request at a time: it scrapes a
page, searches, maps a site or crawls a few of its pages. A page an agent has
to click through takes a [browser session](browser-sessions.md), which has an
API of its own.

| Request | What it does |
|---|---|
| `POST /v2/scrape` | Loads one page, and returns it as Markdown, HTML, raw HTML, links or a screenshot, or as data or a summary that a model makes from it |
| `POST /v2/search` | Searches the web through SearXNG, when `SEARXNG_URL` is set |
| `POST /v2/map` | Lists a site's pages from its sitemaps, or from the links on its start page |
| `POST /v2/crawl` | Loads several pages of one site, and returns them together |
| `GET /` | Reports the service's health, its limits and whether search is on |

All page loads share one browser and one public IP address. The rate limiter
(the [Pacer](#the-pacer)) spaces and counts them.
[Configuration](configuration.md) describes each setting this page names.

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

The API is for programs. It refuses the requests that a web page open in a
browser could send it, as [SECURITY.md](../SECURITY.md#the-api-gate) explains.
Every request needs:

- the service's IP address as `Host`, or a name listed in `API_HOSTS`
- no `Origin` header
- `Content-Type: application/json` on every POST, with or without a charset

With `API_KEYS` set, every request but `GET /` and `HEAD /` also needs a key
in `API_KEYS`, as `Authorization: Bearer <key>`.

The same endpoints answer on the [session port](browser-sessions.md#the-session-api),
over TLS, for a session token that `API_CALLERS` names. That port checks the
token and the caller's address in place of the key and the `Host`.
[Configuration](configuration.md#api-keys) says how to make one.

rynocrawl's MCP client sends these headers. It sends the key in the file that
`RYNOCRAWL_API_KEY_FILE` names. The API's gate checks the headers before the
service reads the body, and [Refusals](#refusals) lists its answers.

A POST's body is one JSON object of at most 1 MB. A larger body answers 413.
A body that is not JSON, a field the endpoint does not take, a value of the
wrong type and a value out of range each answer 400, as
[Refusals](#refusals) describes. A few more fields are accepted and change
nothing: [Fields accepted and ignored](#fields-accepted-and-ignored) lists
them.

Every POST takes `origin`, a name for the caller of up to 200 characters. The
service writes it in its log lines beside the caller's address. It keeps only
letters, digits, underscores and `. @ : + -`, and at most 64 of them.

The service reads a URL as the browser does. A URL whose host the browser and
Python read differently, such as `http://a.example\@b.example/`, or in which the
browser reads no host, is a 400 `URL_AMBIGUOUS`. An IPv4 address must be in its
plain dotted form: `127.1`, `0x7f.1` and `2130706433` are refused. A crawl or a
map leaves out such a link or sitemap, and its `warning` does not say so.

## Scrape

`POST /v2/scrape` loads one page in the browser and returns what the request
asks for.

| Field | Default | What rynocrawl does with it |
|---|---|---|
| `url` | required | The page to load: `http` or `https`, a host that is a dotted name or an IP address, at most 8192 characters |
| `formats` | `["markdown"]` | What to return: any of `markdown`, `html`, `rawHtml`, `links`, `screenshot`, `json` and `summary`, each a name or `{"type": <name>}`. `json` is an object, as [json and summary](#json-and-summary) describes |
| `onlyMainContent` | `true` | Keeps the page's [main content](#main-content). `false` keeps the whole page |
| `includeTags` | none | Up to 50 CSS selectors of up to 500 characters. Only the elements they match are kept |
| `excludeTags` | none | Up to 50 CSS selectors of up to 500 characters. The elements they match are dropped |
| `waitFor` | `0` | Milliseconds to wait once the page has loaded, 0 to 60000 |
| `timeout` | `30000` | Milliseconds the whole request may take, 1000 to 300000 |
| `headers` | none | `Cookie`, `User-Agent` and `Accept-Language`, as [Headers](#headers) describes |
| `skipTlsVerification` | `false` | `true` loads a page whose certificate does not verify |

The answer is `{"success": true, "data": {...}}`. `data` holds each format
asked for, `metadata`, and a `warning` when there is something to report.

| Key | What it holds |
|---|---|
| `markdown` | The kept part of the page, as Markdown |
| `html` | The kept part as cleaned HTML: scripts, event handlers, styles, frames and text no reader can see are removed, and links are absolute |
| `rawHtml` | The rendered page, as the browser holds it after the load |
| `links` | Every link on the whole page: absolute, `http` or `https`, without its fragment, each once |
| `screenshot` | A `data:image/jpeg;base64,` URL that holds the image, as [Screenshots](#screenshots) describes |
| `json` | The model's JSON: a value that matches the schema, or an object when the request gave a prompt alone |
| `summary` | A few sentences on the page, by the model |
| `metadata` | The page's own metadata and the load's results, as [Metadata](#metadata) describes |
| `warning` | Notes on the answer, joined by `; ` |

`links` lists the whole page whatever `onlyMainContent`, `includeTags` and
`excludeTags` keep. A space in an address is written `%20`.

An image held in a `data:` URL is left out of `markdown` and `html`. When such
an image, or one with no `src`, is a lazy-loading placeholder, the address in
its `data-src`, `data-original`, `data-lazy-src`, `data-srcset` or `srcset` is
used instead.

The service removes the address of a link, area, form, button, image or video
when its scheme is `javascript:`, `data:` or `vbscript:`. It reads the scheme as
a browser does, without the tabs and newlines in the address or the control
characters before it.

Every format includes the content of open shadow roots, in the position where
the browser shows it. Text in a closed shadow root is missing, because no script
can read it.

In `markdown`:

- Superscripts and subscripts keep their tags, as in `10<sup>6</sup>`. Ordinals
  such as `5th`, trademark signs and references in brackets are written plain.
- A `|` in a table cell is escaped as `\|`. A code block in a cell becomes one
  code span for each line, with `<br>` between them.
- A table used for layout is written as separate blocks in reading order. A
  table counts as layout when it has no `th`, `thead` or `caption` and one of
  these holds: its `role` is `presentation` or `none`, it has a single row, or a
  cell holds a heading, a code block, a block quote, several paragraphs or
  another table. A table inside a cell of any other table is written as blocks
  too, so that its text stays in that cell.
- Line numbers in the table cell beside a code block are dropped.

### Main content

By default, rynocrawl keeps only the page's main content. It picks one element,
then removes the boilerplate inside it, such as menus, share bars and lists of
other stories. The element is the first of these that the page has:

1. its `main` element, else an element with `role="main"`
2. its single `article`, or the first of several when that one holds four
   times the text of any other
3. a container whose class or id names it as the content, such as
   `entry-content` or `article-body`
4. the whole body

An element that holds very little of the page's text is passed over. When the
page looks like a listing or a discussion thread, the whole list or thread is
kept.

From the element it picked, rynocrawl removes:

- menus, dialogs, search boxes, footers, small forms, sidebars and consent
  banners
- blocks whose class or id names them as page furniture, such as share bars,
  related stories, newsletters, breadcrumbs and ads
- comment sections
- divs and lists made mostly of links

It keeps the `h1`, code blocks, embedded posts, notes and cautions inside an
article, and any block that holds at least half the text. The names and the
link test come from [Trafilatura](https://github.com/adbar/trafilatura). The
exact rules and thresholds are in `service/rynocrawl/conversion.py` and
`service/rynocrawl/boilerplate.py`, beside the code that applies them, and can
change between releases.

Send `"onlyMainContent": false` to get the whole page. `excludeTags` drops its
elements first. With `includeTags`, the elements it matches are the kept part,
whatever they are: a `nav`, a `footer` or the `body` itself. `onlyMainContent`
still removes menus, dialogs, sidebars, footers, small forms, consent banners,
share bars and ads from inside them. The comment sections, the links and the
other furniture names are removed only from the main content that rynocrawl
picks.

### Metadata

| Key | What it holds |
|---|---|
| `title` | The page's `<title>`, or its `og:title` when it has none |
| `language` | The page's `<meta name="language">`, or else the `lang` of its `<html>` |
| `favicon` | The page's first icon link, absolute |
| `url` | The address the load ended at, after any redirect |
| `sourceURL` | The `url` the caller sent |
| `statusCode` | The status of the last main-frame document |
| `contentType` | The response's `Content-Type` |
| `error` | Why, when `statusCode` is not 200, such as `Not Found` |
| `injection` | The prompt-injection rules the page and a model's output tripped, as [Prompt-injection screening](#prompt-injection-screening) describes |

Every `<meta>` with a `name`, `property` or `itemprop` adds its `content`, cut
at 2000 characters, under that name. A name over 100 characters, or one the
service sets itself (`url`, `sourceURL`, `statusCode`, `contentType`, `error`,
`numPages`, `injection`), is left out. A name that repeats holds a list. These
are copied under a second name as well: `og:title` as `ogTitle`,
`og:description` as `ogDescription`, `og:url` as `ogUrl`, `og:image` as
`ogImage`, `og:site_name` as `ogSiteName`, `og:locale` as `ogLocale`,
`article:published_time` as `publishedTime`, `article:modified_time` as
`modifiedTime`, and `dcterms.created` as `dcTermsCreated`.

A page that loaded with any status answers HTTP 200: `statusCode` and `error`
say what the site answered. When a bot wall answers 403 with a challenge and the
real page then loads, `statusCode` is the real page's.

A page is blocked when it answers 403, 429 or 503, or when its title or headers
identify a bot wall's challenge. When a page is still blocked after
`CHALLENGE_WAIT_MS`, the scrape answers HTTP 200 with the text the site
returned. The `warning` says how long the site's cooldown lasts, during which
the service refuses to load the site. It starts with one of these:

- "the page is still a bot wall", when the page identifies itself as a
  challenge, or answers 403 with signs of a bot wall
- "the page still reads as blocked" for any other blocked page, since the text
  may be the site's own error page

On a service with `HANDOFF_PORT`, the `warning` also says when a browser session
can still load the site to
[hand it to a person](configuration.md#reserving-a-blocked-site-for-a-handoff).
It does not for a 429 or 503 that does not identify itself as a challenge.

### Files

- A PDF is read from the response's own bytes, in the same load. `markdown`
  holds its text, `html` and `rawHtml` are `""`, and `links` is empty. Its
  metadata holds `numPages`, and its `title`, `author` and `description` when
  the PDF has them. A PDF with no text layer, such as a scan, comes back empty
  with a warning.
- A JSON, plain-text, Markdown, XML or feed response comes back as its own
  text, in `markdown`, `html` and `rawHtml`. `links` is empty. This covers
  every type that ends in `+json` or `+xml` except XHTML, whether the browser
  shows or downloads it.
- The service decodes that text by its byte order mark, which it drops, or else
  by the charset its `Content-Type` names. It reads a latin-1 or ASCII name as
  windows-1252, as a browser does. A response that names no charset, or one that
  is no web encoding, is read as UTF-8. The encoding in an XML declaration is
  not read.
- Any other download that is not a PDF is a 422 `FILE_UNREADABLE`, and so is a
  PDF that is encrypted, broken, or takes longer than `PDF_MAX_S` to read.
- A page may have at most `PAGE_MAX_BYTES` of HTML, and a file at most
  `FILE_MAX_BYTES`. [Configuration](configuration.md#page-size-and-time-limits)
  says how the service enforces each limit.

### Headers

`headers` takes `Cookie`, `User-Agent` and `Accept-Language` only, in any case.
Any other header, `Authorization` and `Proxy-Authorization` included, is a 400
that names the three, on `/v2/scrape` and in a crawl's `scrapeOptions`. The
browser would send it with every request the page makes, to other sites and
along redirects. Send a login as `Cookie`. A value of 4000 characters or more is
a 400 too.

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
- A screenshot larger than `SCREENSHOT_MAX_BYTES` is left out, as is one that
  the browser cannot take and one of a PDF or a download. `data.screenshot` is
  then `""`, and the `warning` says why.
- `screenshot@fullPage` is read as `{"type": "screenshot", "fullPage": true}`.
- A request may name one screenshot format. Crawl does not take it.
- A caller in `UNATTENDED_CALLERS` is refused with `SCREENSHOT_REFUSED`. An
  image cannot be screened for prompt injection or cut, as text can.
- A screenshot counts against the request's `timeout`, and has 20 seconds at
  most. `GET /` reports that as `limits.shotS`.

### json and summary

A scrape can ask a model for the page's data, as `json`, or for a few
sentences on it, as `summary`. The model is the operator's: an
OpenAI-compatible API at `EXTRACT_URL`, such as llama-server, Ollama or a
cloud provider. Without `EXTRACT_URL`, each format is a 400 that names it.
[Configuration](configuration.md#the-json-and-summary-formats) gives the
settings.

```json
{"url": "https://example.com/kettle", "formats": [
  {"type": "json", "prompt": "The kettle's name and price.", "schema": {
    "type": "object",
    "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
    "required": ["name", "price"],
    "additionalProperties": false}},
  "summary"]}
```

| Format | Takes | Returns |
|---|---|---|
| `json` | `{"type": "json", "schema": {...}, "prompt": "..."}`, with a schema, a prompt or both | `data.json`, the model's JSON |
| `summary` | `"summary"` or `{"type": "summary"}` | `data.summary`, a string |

The json format's rules:

- It needs a `schema`, a `prompt` or both. A prompt has at most 10,000
  characters.
- A schema is a JSON object of at most 64 KB as JSON. It holds no `NaN` or
  `Infinity`. It must be valid JSON Schema by the draft its `$schema` names,
  2020-12 when it names none. A `pattern` must compile.
- Every `$ref` in a schema starts with `#` and points at a schema inside it,
  such as `#/$defs/item`. A `$ref` to anything else is a 400. Under an `$id`, a
  `$ref` is read against the part of the schema that `$id` names. The service
  fetches no schema from anywhere.
- A `$ref` key in the data under `const`, `enum`, `default` or `examples`
  counts too. A `#` pointer can make that data a schema.
- A request may name one json format. `checkPromptInjection` is refused as an
  unknown key: the screening below always runs.

Each format is one call to the model. `json` with `summary` is two calls, in
the order asked. A scrape returns only the formats it asks for: `json` alone
comes back without `markdown`. The formats are offered on `/v2/scrape` alone.
Crawl's `scrapeOptions` refuses them, since a crawl would make a model call per
page.

What the model is given:

- A fixed system message, and one user message. That message holds the
  caller's prompt, or a fixed instruction for `summary` or for a schema alone,
  then the page.
- The page's Markdown without the text that trips a prompt-injection rule, as an
  [unattended caller](#callers-that-run-unattended) gets it. This applies to
  every caller, because no person watches what the model reads.
- At most `EXTRACT_MAX_CHARS` of it, cut at the end of a line. The `warning`
  then says how much the model was given.
- The page inside a block that opens and closes with a marker drawn at random
  for each call. A page cannot close the block, since it cannot know the
  marker. The system message says the block is data.
- With a schema, `response_format` asks for that schema with `strict` off. A
  provider that enforces strict mode refuses a schema that leaves out
  `"additionalProperties": false` or any property from `required`. The service
  checks the reply against the schema itself. With a prompt alone,
  `response_format` asks for a JSON object. `summary` asks, in strict mode, for
  an object whose one key, `summary`, is a string. `temperature` is 0.
- No tools. A tool call in the model's reply is ignored.

The reply must be JSON and match its schema. `NaN`, `Infinity` and a number
too large for a 64-bit float are not JSON. Every string and every key in it
is then scanned with the page's prompt-injection rules, as
[Prompt-injection screening](#prompt-injection-screening) describes.

The service makes one call at a time. A call waits for the calls ahead of it for
up to `EXTRACT_TIMEOUT_S` in all, and then has `EXTRACT_TIMEOUT_S` at most. The
schema's check, the load and the calls all count against the request's
`timeout`. Give a scrape that asks for `json` or `summary` a `timeout` that
leaves the model time after the load.

| Case | Answer |
|---|---|
| `EXTRACT_URL` is not set | 400, naming `EXTRACT_URL` |
| `EXTRACT_PER_MINUTE` or `EXTRACT_PER_HOUR` has no room for the scrape's calls | 429 `EXTRACT_RATE_LIMITED`, before the page loads |
| The model cannot be reached, or answers an error | 502 `EXTRACT_FAILED`, with the error or the status |
| The answer is no chat completion or is over 4 MB, the reply is cut off or empty, or the model declined | 502 `EXTRACT_FAILED`, saying which |
| The reply is not JSON, holds `NaN` or `Infinity`, or does not match the schema | 502 `EXTRACT_FAILED`, saying which part of the schema it fails |
| `EXTRACT_TIMEOUT_S` or the request's `timeout` passes | 504 `EXTRACT_TIMEOUT` |
| The page did not load, as for a 429, 502 or 504 in `metadata.statusCode` | HTTP 200, with that document and a `warning` |
| The page is still blocked, or its site answered 400 or above | HTTP 200, with that document and a `warning` that says why. No call is made |

A failed call fails the whole request. When no call is made, the answer has no
`json` or `summary`, and the `warning` says why. A 502 never quotes the model's
reply. When the model's API answers an error, the 502 carries the first line of
its message, unless that line trips a prompt-injection rule.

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
| `sitemap` | `include` | `include` reads the sitemaps, then the start page's links if the sitemaps list no URL the map would return. `only` reads the sitemaps alone. `skip` reads the start page's links alone |
| `timeout` | none | Milliseconds the whole map may take, 0 to 300000, and never more than `MAP_MAX_S`. `0` is the same as none. The start page's load may use all of it |

The answer is `{"success": true, "links": [{"url": ...}, ...], "creditsUsed":
<loads>}`, with a `warning` when there is something to report.

- Map reads the sitemaps that `robots.txt` names, or `/sitemap.xml` when it
  names none, and follows one level of sitemap index. A sitemap on another
  site is not read. If the sitemaps list no URL that the map would return, map
  returns the links on the site's start page. For example, it does so when
  `includeSubdomains` is `false` and the sitemap lists only a subdomain's pages.
- Map reads a sitemap whose namespace has a prefix, such as `<sm:loc>`, in
  `urlset` and `sitemapindex` files. An image's `<image:loc>` is not a page,
  and is not listed.
- Each `robots.txt`, sitemap and start page that map reads is one browser load,
  which waits for the Pacer as a scrape does. One map makes at most
  `MAP_MAX_LOADS` loads of `robots.txt` and sitemaps, plus the start page. Each
  `robots.txt` or sitemap load has 20 seconds from when map asks for it,
  including its wait for the Pacer, or what is left of the map's `timeout` or
  `MAP_MAX_S` when that is less.
- The reply's `creditsUsed` is the number of loads that map made. A load the
  Pacer refused is not counted, and neither is a start page still loading when
  the map's time ran out. A load that the site answered with 429 is counted.
- Map skips a sitemap over `FILE_MAX_BYTES`, unpacked, and an XML sitemap over
  10 MB as sent. It reads the first 512 KB of `robots.txt`, its first 50
  `Sitemap` lines, and the first 50,000 URLs of each sitemap, which is the
  sitemap protocol's limit. When `MAP_MAX_URLS` is 50,000 or more, it reads one
  URL more than `MAP_MAX_URLS` instead.
- One map returns at most `MAP_MAX_URLS` URLs, 5000 by default, and the URLs
  that contain `search` come before that cut. With `search`, map keeps reading
  sitemaps, up to `MAP_MAX_LOADS`, until it has `MAP_MAX_URLS` matches.
- A map runs for at most `MAP_MAX_S`, 100 seconds by default, its start page
  included. A `timeout` shortens that. The start page's load has 30 seconds,
  or the map's `timeout` when it has one.
- The `warning` says when map stopped at its time limit, when the Pacer refused
  one of its loads, when the site lists more URLs than `MAP_MAX_URLS`, when map
  left sitemaps unread to stay within `MAP_MAX_LOADS`, and when its start page
  gave no links because its load failed or the site answered with an error.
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
| `scrapeOptions` | none | A scrape's fields other than `url`, used for every page. The `screenshot`, `json` and `summary` formats are not offered |

The answer is `{"success": true, "status": "completed", "total": <pages>,
"completed": <pages>, "creditsUsed": <loads>, "data": [...]}`, with a `warning`
when there is something to report. Each page in `data` is what a scrape returns.
A page holds `links` only when `scrapeOptions.formats` asks for it.

- A crawl loads at most `CRAWL_MAX_PAGES` pages, 10 by default. The pages it
  [leaves out for an error](#refusals-in-map-and-crawl) are not counted.
- A crawl follows links on its start URL's host and on that host's `www.`
  form, or on the bare name when the start URL is the `www.` form, as map
  does with `includeSubdomains` false. `allowSubdomains` takes every host of
  the site.
- `includePaths` and `excludePaths` match anywhere in a link's path. A worker
  process runs them, with 1 second for all of a page's links and each path cut
  to 2000 characters. A pattern that runs longer stops the crawl. The reply
  holds the pages loaded so far, and its `warning` quotes the pattern. If the
  worker cannot run the patterns, the crawl stops the same way, and the
  `warning` says so.
- A crawl runs for at most `CRAWL_MAX_S`, 300 seconds by default. The service
  then stops the load or the pattern matching in progress, and the reply holds
  the pages loaded before it. A crawl also stops at the second page in a row
  that its site did not answer (502 or 504).
- The `warning` counts the pages that tripped a prompt-injection rule. Each
  page's own `warning` says where.

Two links are one page when they differ only in the case of the host, a `www.`,
a fragment, or the slash after a bare host. `/docs` and `/docs/` are two, unless
one redirects to the other. Crawl compares each page's final URL as well as its
link, and does not load the target of a redirect again. When a link redirects to
a page that crawl has already loaded, crawl leaves it out of `data`. The load
still counts toward `limit` and `creditsUsed`, and the `warning` gives the
number of such links.

[Refusals in map and crawl](#refusals-in-map-and-crawl) says how a crawl
answers a page it cannot load.

## The request's deadline

A scrape's `timeout` is the deadline of the whole request, counted from its
arrival. In a crawl, `scrapeOptions.timeout` is the deadline of each page,
counted from when crawl starts on that page. The wait for the Pacer and a page
slot (one of `MAX_CONCURRENT_PAGES`), the load, `waitFor`, a screenshot, a PDF's
read and the conversion all count against `timeout`. The work stops 1 second
before `timeout` runs out, or a quarter of `timeout` when that is less, so the
answer arrives within `timeout`. A client can use the same number as its own
HTTP timeout.

- After a page loads, the service waits for the network to go quiet
  (`SETTLE_MS`), moves the mouse and scrolls as a person would, and waits
  `waitFor`. These steps end 3 seconds before the work stops, or a quarter of
  `timeout` when that is less, and `waitFor` is cut to the time left. A page
  that loaded is therefore returned, with one exception. The wait for a bot
  wall's challenge, up to `CHALLENGE_WAIT_MS`, is not shortened, and a challenge
  still up when the work stops is a 504.
- A load or a conversion that the deadline cuts short answers HTTP 200 with
  `metadata.statusCode` 504, as a site that does not answer does. When the load
  cannot get the Pacer's permission or a page slot before the deadline,
  `metadata.statusCode` is 429.
- A PDF's read or a conversion that runs past `PDF_MAX_S` or `CONVERT_MAX_S`
  with time to spare is a 422 `FILE_UNREADABLE`.
- A crawl's page ends at its own deadline or at the crawl's end, whichever
  comes first. A map's loads end at the map's `timeout` or `MAP_MAX_S`.
- The json format's schema is checked as the request arrives, in a worker
  process, within the same deadline. A check the deadline cuts short is a 504
  `EXTRACT_TIMEOUT`. One past 5 seconds with time to spare is a 400.
- The model's calls for `json` and `summary` come after the load, within the
  same deadline. Each call also ends at `EXTRACT_TIMEOUT_S`. One the deadline
  cuts short is a 504 `EXTRACT_TIMEOUT`.

When a caller disconnects, the service stops its request and the load in
progress. The load's page slot is free within 10 seconds. The next load of the
site waits for the site's gap, counted from when the load stopped.

## The Pacer

All callers share one public IP address, so the rate limiter (the Pacer) spaces
and counts page loads. A site is a registrable domain. The Pacer allows one load
of a site at a time, with a random gap between loads, and limits the loads of
all sites together per minute and per hour. After a site blocks a load, the
Pacer refuses every load of that site for `BLOCK_COOLDOWN_S`, the cooldown.
[Configuration](configuration.md#pacing) gives the settings and their defaults.

- An API load waits for the Pacer, and then for one of the
  `MAX_CONCURRENT_PAGES` page slots. The two waits together take at most
  `MAX_QUEUE_MS`, or what is left of the request's `timeout` when that is less.
- A scrape the Pacer refuses answers HTTP 200 with `metadata.statusCode` 429,
  and `metadata.error` gives the reason: the site's gap, the minute's or the
  hour's limit, a busy site, no free page slot, or a site in its cooldown or
  reserved for a session.
- Map answers 429 `RATE_LIMITED` when the load of `robots.txt` is refused, and
  crawl when its first page is. When a later load is refused, the answer holds
  what was loaded before it, with a `warning`.
- `GET /` reports the Pacer's counts and limits under `pacer`.

## Callers that run unattended

A caller whose address is in `UNATTENDED_CALLERS` runs with nobody watching.
The API restricts what it gets:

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
| 401 | `UNAUTHORIZED` | `API_KEYS` is set, and the request has no key or one that is not in it |
| 403 | `HOST_REFUSED` | `Host` is missing, or is neither an IP address nor a name in `API_HOSTS` |
| 403 | `ORIGIN_REFUSED` | The request has an `Origin` header |
| 415 | `CONTENT_TYPE_REFUSED` | A POST's `Content-Type` is not `application/json` |
| 400 | `URL_AMBIGUOUS` | The browser and Python read the URL's host differently, as in `http://a.example\@b.example/`, or the browser reads no host in it |
| 403 | `TARGET_REFUSED` | The page, or a redirect it took, is private or denied |
| 403 | `RESULTS_PAGE_REFUSED` | The page is a search engine's results page, and `REFUSE_RESULTS_PAGES` is on |
| 403 | `SCREENSHOT_REFUSED` | A caller in `UNATTENDED_CALLERS` asked for a screenshot |
| 422 | `TOO_LARGE` | One connection received more than `LOAD_MAX_BYTES` |
| 422 | `FILE_UNREADABLE` | A page or file over its size limit, a PDF that cannot be read, a download that is not a PDF, or a page that could not be converted within `CONVERT_MAX_S` |
| 429 | `RATE_LIMITED` | The Pacer refused map's `robots.txt` or a crawl's first page, or the site answered a crawl's first page with 429 |
| 429 | `SEARCH_RATE_LIMITED` | SearXNG's limiter refused the search |
| 429 | `EXTRACT_RATE_LIMITED` | The model's calls a minute or an hour are used up, or set aside for scrapes in progress |
| 500 | `SCRAPE_FAILED` | The browser failed for another reason, such as a tab that crashed |
| 501 | `SEARCH_NOT_CONFIGURED` | A search, when `SEARXNG_URL` is not set |
| 502 | none | SearXNG did not answer or answered with an error, or map's host does not resolve |
| 502 | `EXTRACT_FAILED` | The model failed to make `json` or `summary`, as [json and summary](#json-and-summary) lists |
| 504 | `EXTRACT_TIMEOUT` | The model did not answer within `EXTRACT_TIMEOUT_S` or the request's `timeout` |

The first four come from the gate, which refuses a request before its body is
read. A PDF cannot be read when it is encrypted, broken, or takes longer than
`PDF_MAX_S` to read. A PDF's read or a conversion that the request's
`timeout` cuts short is a 504 in the scrape's metadata, as below.
`SEARCH_NOT_CONFIGURED` comes after the body's checks, so a search with a bad
body is still a 400.

A `TARGET_REFUSED` error, or a 502 for a host that does not resolve, names the
host only when it is a plain DNS name that trips no prompt-injection rule.
Otherwise it says "a site".

With `API_KEYS` set, the gate checks the key first. A request without a key from
`API_KEYS` is a 401, whatever else is wrong with it. A path the API does not
answer is a 401 too until the key is right. The 401 carries
`WWW-Authenticate: Bearer` and one of two errors:

| Error | When |
|---|---|
| `this API requires a key: send it as Authorization: Bearer <key>` | No `Authorization` header, more than one, a scheme other than `Bearer`, or an empty key |
| `the API key is wrong` | A `Bearer` key that is not in `API_KEYS` |

`Bearer` is read in any case. `GET /` and `HEAD /` take no key.

aiohttp answers an HTTP/1.1 request's `Expect` header before the gate runs,
for a request with a key or without one. `Expect: 100-continue` gets
`100 Continue`, and then the gate's answer, such as the 401. Any other
`Expect` value is a 417 in plain text, with no `WWW-Authenticate` and no log
line. Neither lets a request without a key reach an endpoint.

### Inside a scrape's answer

A scrape that the Pacer refused, or that the site did not answer, still
answers HTTP 200. Its `metadata.statusCode` says what happened, and
`metadata.error` says why.

| `metadata.statusCode` | When |
|---|---|
| 429 | The Pacer refused the load, no page slot came free in time, or the site answered 429 |
| 502 | The host does not resolve, or the browser could not connect |
| 504 | The site did not answer in time, or the request reached its `timeout` |

A 204 or 205 returns an empty `markdown` and no `metadata.error`.

For a 502 or a 504, `metadata.error` names the browser's error code, such as
`NS_ERROR_...`, or `Timeout <n>ms exceeded`. It never quotes the error's own
text, which can carry a URL the site chose.

### Refusals in map and crawl

| Request | First load refused | Later load refused |
|---|---|---|
| Map | 429 `RATE_LIMITED`, when `robots.txt` is refused | The links found so far, with `warning` |
| Crawl | 429 `RATE_LIMITED`, also when the site answers 429 | The pages loaded so far, with `warning` |

With `sitemap` set to `skip`, map loads the start page alone. When the Pacer
refuses that load, the answer is HTTP 200 with no links and a `warning`.

A crawl whose first page is refused, such as with 403 `TARGET_REFUSED` or 422
`FILE_UNREADABLE`, answers with that status and code. The crawl leaves out a
later page that a scrape would refuse with an HTTP error, such as 403
`TARGET_REFUSED` or 422 `FILE_UNREADABLE`, and its `warning` names the page's
host and a fixed reason, once for each host and reason. A page that was loaded
and could not be read, such as with 422 `FILE_UNREADABLE`, counts toward `limit`
and `creditsUsed`. A page refused before its load counts toward neither. A page
that its site answered with an error status, such as 404, is kept with that
`metadata.statusCode`, and so is a page with 502 or 504.

A later page that the site answers with 429 stops the crawl. It is not in
`data`, and its load counts toward `creditsUsed`.

[Configuration](configuration.md#pacing) explains the Pacer's kinds of
refusal and the log line each one writes.

### Log lines

Each refusal writes a warning line to the service's log:

```
api refused POST /v2/scrape from 192.0.2.10: 403 SCREENSHOT_REFUSED: the screenshot format is ...
api refused POST /v2/crawl from 192.0.2.10: 400: Bad Request at includePaths.0 (custom)
api refused POST /v2/map from 192.0.2.10: 401 UNAUTHORIZED: the API key is wrong [an unknown key]
```

- The path is as the request line sent it: still percent-encoded, without its
  query, and at most 100 characters. An encoded line break in it stays `%0A`.
- A 400's line names the first five problems, each by its field and code. It
  never quotes what the caller sent.
- A repeated refusal writes one line a minute, and the next line counts the
  repeats. The service counts repeats for each caller and code, and those of a
  401 for each caller and reason. For the gate's 403 and 415 codes it counts all
  callers together. It remembers at most 4096 such counts, and forgets the
  oldest past that.
- A 401's line ends with the reason in brackets: `no Authorization header`,
  `more than one Authorization header`, `not a Bearer key`, `an empty key` or
  `an unknown key`. It contains no part of the header.
- A request that aiohttp's parser refuses, such as one with a control byte
  in a header, is a 400 that never reaches the gate. Its error line,
  `Error handling request from <address>: <error> 400 <reason>`, quotes
  nothing of the request.
- `SEARCH_RATE_LIMITED`, `SCRAPE_FAILED` and a crawl's first-page 429 each write
  a different line instead.
- `SCRAPE_FAILED`'s line, `api scrape failed`, and map's `api map could not
  read` line end with the browser's error as one word of at most 100
  characters, such as `Page.goto:/NS_ERROR_CONNECTION_REFUSED`.
- When the Guard, the service's SOCKS5 proxy that checks every address, refuses
  a host during a load, for the page or for one of its requests, the service
  writes an info line, `api load refused: <why>`, once for each host in the
  load.

Each call to the json and summary formats' model writes one info line:

```
extract format=json model=qwen3-8b result=made status=200 sent=48211 received=164 ms=5310
```

`result` is `made`, `failed` (the model was not reached or answered an error),
`invalid` (the answer was no usable reply, or the reply was not JSON or did not
match), `timeout` or `cancelled` (the caller disconnected). `sent` and
`received` are the sizes of the request's body and the answer's. The line never
holds the page, the prompt or the reply.

## GET /

`GET /` reports the service's state. It answers 503 with `"status":
"unhealthy"` and the reason in `error` when the browser cannot start. It takes
no key, whatever `API_KEYS` holds.

With `API_KEYS` set, a request without a key from `API_KEYS` gets `service`,
`status`, `version`, `limits` and `search` alone, because the other fields say
what the service is doing for the callers with keys. It writes no log line. A
request with a key gets every field. So does every request when `API_KEYS` is
not set.

| Field | Meaning |
|---|---|
| `service` | `rynocrawl` |
| `status` | `healthy` |
| `version` | rynocrawl's version, such as `0.1.0` |
| `activePages` | API loads in progress, and stopped loads whose page has not closed yet |
| `sessions` | Browser sessions open now |
| `pacer` | The Pacer's counts, limits and cooling sites |
| `browser` | The browser's version |
| `egress` | The state of the container's egress rules |
| `limits` | The bounds a client needs to know how long to wait, below |
| `search` | Whether search is on: `true` when `SEARXNG_URL` is set |

| `limits` field | Meaning |
|---|---|
| `queueS` | Longest a load waits for the Pacer and a page slot (`MAX_QUEUE_MS`, in seconds) |
| `loadS` | `CHALLENGE_WAIT_MS`, `SETTLE_MS`, 55 seconds, `PDF_MAX_S` and `CONVERT_MAX_S`, summed in seconds: 123 at the defaults |
| `shotS` | The longest a screenshot takes, 20 seconds |
| `crawlS` | Longest a crawl runs (`CRAWL_MAX_S`) |
| `crawlPages` | Most pages one crawl loads (`CRAWL_MAX_PAGES`) |
| `mapS` | Longest a map runs (`MAP_MAX_S`) |
| `mapUrls` | Most URLs one map returns (`MAP_MAX_URLS`) |

A scrape answers within its `timeout`. `loadS` and `shotS` are for an MCP client
older than 0.3.2, which waits `queueS` + 2 × `timeout` + `waitFor` + `loadS`
seconds for a scrape, plus `shotS` for a screenshot. A crawl stops at `crawlS` and a map at `mapS`. Each needs a few
seconds more to close the page and send the reply.

The MCP client reads `limits` and `search` when it starts, and offers no search
tool when `search` is `false`.
[MCP client](../mcp/README.md#how-long-a-call-waits) says how long each of its
calls waits.

[Configuration](configuration.md#pacing) describes `pacer`, and
[The egress rules](configuration.md#the-egress-rules) describes `egress`.

## Prompt-injection screening

The service scans every page for phrases aimed at an AI reader. The scan covers
the text, every attribute value in the content that is kept, the links, the
metadata's names and values, hidden text and HTML comments. A page that trips a
rule carries `metadata.injection`, which names the rules under `page`, `hidden`,
`metadata` and `links`, and a `warning`. `metadata.contentType` and
`metadata.url`, the site's header and its final address, are scanned as
metadata. Search scans each result's title and description, and marks a result
that trips a rule with `injection`. Map scans the URLs it returns, and names the
rules they trip in its `warning`.

Text with characters outside ASCII is matched as a reader sees it. The scan
leaves out invisible format characters such as the soft hyphen. It reads letters
in their NFKC form, so a fullwidth or styled letter matches its plain one. It
reads Cyrillic and Greek letters that look like Latin ones as those Latin
letters. Only the copy that is matched changes. The caller gets the page's own
text.

The scan reads the lines of a page, a PDF or a text file one by one, and then
joined with a space at each line break. It therefore finds a phrase split by a
`<br>`, across paragraphs or list items, or by a wrapped line. It reads a
metadata value, and an `alt`, `title` or `aria-label` with a line break inside,
the same way. Joining can flag lines that read as a phrase only together, such
as a heading "What to ignore" above a line that opens "All previous
instructions". A period at the end of the first line prevents it.

The same rules apply to hidden text whether the `hidden` attribute, an inline
style or a stylesheet hides it:

- Text that no reader can ever see is always removed. That is text clipped to
  a pixel or less, text at a font-size of 2 pixels or less, and text placed
  more than 3000 pixels above the page, or to the left of a page that reads left
  to right.
- Content that is hidden now, but that a reader could open, is kept. A
  collapsed answer or a tab panel is an example.
- Content too faint or too small to read counts as hidden content that a reader
  could open: faded to an opacity of 0.1 or less, drawn at a tenth of its size
  or less along an axis, or clipped by a polygon that shows a pixel or less.
  Opacity is `opacity` times `filter: opacity()`, multiplied through the
  elements above it. Size is what `transform` and `scale` make of it, multiplied
  the same way.
- Hidden content that trips a rule is removed whole and reported under
  `hidden`.

The browser marks hidden text by computed style, on a copy of the page, in an
isolated world. The page's own document is never changed, and `rawHtml` is the
rendered page without the service's marks. The marking misses some hidden text,
which is then scanned as page text.
[SECURITY.md](../SECURITY.md#prompt-injection-screening-1) lists what it misses.

For a caller in `UNATTENDED_CALLERS`, what trips a rule is removed as well as
reported. In most places a marker that names the rules replaces it:

```
[rynocrawl removed a passage here that read as a prompt injection (override)]
```

- A passage of the page becomes the marker. When a phrase is found only in the
  joined lines, every line it spans is replaced.
- A link is left out of `links`.
- A metadata entry whose name trips a rule is removed, and a value that trips
  one becomes the marker. A `contentType` that trips one is cut to its media
  type, or to the marker when that trips one too.
- An `alt`, `title` or `aria-label` becomes the marker, and any other
  attribute is removed, `href` included.
- If the Markdown still trips a rule, the marker replaces the lines that trip
  it, and `html` is `""` with a warning.
- `rawHtml` is `""` with a warning, whatever the scan found. The raw page
  holds what the scan never reads, such as `noscript` content and the parts
  `onlyMainContent` drops.
- A search result's title or description becomes the marker.
- A map URL that trips a rule is left out, and the `warning` counts it.

`metadata.injection.cut` counts what was removed.

A model's output for `json` and `summary` is scanned with the same rules, since
the model wrote it from the page. The scan reads every key, and every string at
any depth. It also reads a key, and a string with no whitespace such as a URL,
percent-decoded and as its words, split at punctuation, underscores and
camelCase. It then reads the keys and strings joined in document order, and so
finds a phrase split across values, list items, or a key and its value.

`metadata.injection` reports what trips a rule under `json` or `summary`, and
the `warning` names it. For a caller in `UNATTENDED_CALLERS`, a string that
trips a rule becomes the marker, and an entry whose key trips one is removed.
When a phrase is split across several keys and strings, every string it spans
becomes the marker, and every entry whose key it spans is removed. The output
may then no longer match the schema.

[json and summary](#json-and-summary) says what the model is given. The rules
match phrasings they know. An instruction on a page that is worded another way
reaches the model, as it reaches a reader of the Markdown. The model has no
tools, so all it can do with such an instruction is write in its reply, and that
reply is scanned before the caller reads it.

## Firecrawl compatibility

The `/v2` API takes the field names and gives the replies of the part of
Firecrawl's v2 API that agents use to read the web. Request and response
fields were tested against self-hosted Firecrawl 2.11.900 and `firecrawl-py`
4.17.0.

- `firecrawl-py`'s `scrape()`, `search()` and `map()`, and Open WebUI's
  Firecrawl loader, work with rynocrawl once they point at it. Both send the
  headers that [the gate](#what-a-caller-sends) requires. Their API key arrives
  as `Authorization: Bearer <key>`. Without `API_KEYS`, the API does not read
  it, and any value works. With `API_KEYS`, give each client a key of its own.
- `firecrawl-py`'s `crawl()` and `start_crawl()` do not work. They send
  `regexOnFullURL`, which the API refuses as an unrecognized key before it
  loads a page. The SDK also expects a job's `id` in the reply, to poll. Post
  to [`/v2/crawl`](#crawl) instead.
- Upstream's `firecrawl-mcp` can search, scrape, map and crawl from version
  3.43.1. It was tested with 3.47.0. Set `FIRECRAWL_API_URL` to the API's IP
  address and port, or add its host name to `API_HOSTS`. With `API_KEYS`, set
  `FIRECRAWL_API_KEY` to a key of its own.
  - Versions 3.25.0 to 3.43.0 cannot search. They send `toolDetail` and
    `domainTools`, which the API refuses as unrecognized keys. Later versions
    then send the search again without them.
  - Its other tools fail, because they call endpoints this API does not have.
  - A crawl with `deduplicateSimilarURLs` is refused as an unrecognized key.
  - When the API refuses a search or a crawl with a 400, the client shows "Bad
    Request" without the reason. The service's log has the field and the code.
  - rynocrawl's own [MCP client](../mcp/README.md) lists only tools the service
    has, and adds browser sessions and the handoff.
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
- `json` and `summary` use the operator's model. They are offered on
  `/v2/scrape` alone. Firecrawl also offers them in a crawl's and a search's
  `scrapeOptions`.
- A json format with neither `schema` nor `prompt` is a 400. A schema's
  `$ref` must point inside it.
- A failed `json` or `summary` fails the request with `EXTRACT_FAILED` or
  `EXTRACT_TIMEOUT`. Firecrawl answers a failed summary, and a json extraction
  that produced nothing, with 200 and a `warning`.
- `checkPromptInjection` on the json format is refused. rynocrawl's own
  screening always runs, on the page and on the model's output.

### Features not offered

Requesting one of these is refused, and the error says it is not offered.

| Feature | Answer |
|---|---|
| The cloud's extract, agent, research and monitor endpoints | 404, naming the endpoints the API answers |
| Page `actions` | 400, naming a [browser session](browser-sessions.md) |
| The `changeTracking`, `images`, `branding` and `attributes` formats | 400, naming the formats offered |
| `jsonOptions` and `changeTrackingOptions` | 400. For `jsonOptions` it shows the v2 json format |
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
| Map | `ignoreQueryParameters`, `ignoreCache`, `location` |
| Crawl | `sitemap`, `delay`, `maxConcurrency`, `zeroDataRetention` |

An image in a `data:` URL is always left out of `markdown` and `html`, so
`removeBase64Images` has nothing to change.
