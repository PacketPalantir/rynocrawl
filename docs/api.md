# API

The `/v2` API reads the web for an agent one request at a time: it scrapes a
page, searches, maps a site or crawls a few of its pages. A page an agent has
to click through takes a [browser session](browser-sessions.md), which has an
API of its own.

| Request | What it does |
|---|---|
| `POST /v2/scrape` | Loads one page, and returns it as Markdown, HTML, raw HTML, links or a screenshot, or as what a model makes of it |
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

With `API_KEYS` set, every request but `GET /` and `HEAD /` also needs a key
in `API_KEYS`, as `Authorization: Bearer <key>`.
[Configuration](configuration.md#api-keys) says how to make one.

rynocrawl's MCP client sends all of these. It sends the key when
`RYNOCRAWL_API_KEY_FILE` names one. The refusals are listed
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
| `formats` | `["markdown"]` | What to return: any of `markdown`, `html`, `rawHtml`, `links`, `screenshot`, `json` and `summary`, each a name or `{"type": <name>}`. `json` is an object, as [json and summary](#json-and-summary) describes |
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
| `html` | The kept part as cleaned HTML: scripts, event handlers, styles, frames and text no reader can see are removed, and links are absolute |
| `rawHtml` | The rendered page, as the browser holds it after the load |
| `links` | Every link on the whole page: absolute, `http` or `https`, without its fragment, each once |
| `screenshot` | A `data:image/jpeg;base64,` URL that holds the image, as [Screenshots](#screenshots) describes |
| `json` | What the model made of the page: an object that matches the schema, or that the prompt shaped |
| `summary` | A few sentences on the page, by the model |
| `metadata` | What the page says about itself, and what the load found, below |
| `warning` | Notes on the answer, joined by `; ` |

`links` lists the whole page whatever `onlyMainContent`, `includeTags` and
`excludeTags` keep. An image held in a `data:` URL is left out of `markdown`
and `html`. A link, area, form or button whose address has the scheme
`javascript:`, `data:` or `vbscript:` loses that address. The scheme is read
as a browser reads it, with tabs and newlines dropped.

By default, rynocrawl keeps only the page's main content. It takes the first
of these that the page has:

1. its `main` element, else an element with `role="main"`
2. its single `article`, or the first of several when that one holds four
   times the text of any other
3. a container whose class or id names it as the content, such as
   `entry-content` or `article-body`
4. the whole body

A candidate too small to be the content is passed over. So is one that is
too small once its cookie banner, menus and the like are dropped, and the
whole body is kept. A `main` that holds several articles is a feed. One that
is not a feed wins over it.

The names come in three kinds, tried in turn: an article's body, such as
`entry-content`, then a story's, such as `story-body`, then the page's
content, such as `content-main`. A named container must hold four times the
text of any other with the same kind of name. Several alike in size are a
listing's entries. The whole body is then kept. When a container of a later
kind holds four times the text of the one picked, the next kind is tried. A
named container keeps the page's first `h1` with it.

Menus, sidebars, dialogs, footers, small forms and cookie banners are dropped
from what is kept. So are blocks whose class or id names page furniture:
share bars, related stories, newsletters, bylines, tags, ads, teasers and
comment sections. A span or paragraph inside a paragraph, or a span with
text beside it, is part of a sentence and stays, whatever its name.

Divs and lists made mostly of links go too, as a list of other stories does.
A short one is under 100 characters, or under 300 when it is the last of its
siblings. These go:

- a short one whose links hold over 80 percent of its text, or have no text
  at all
- a short one with two or more links, over 80 percent of them under ten
  characters, that hold over half of its text
- a short div with three or more children and a link, when it holds no
  paragraph
- one whose single link is over 100 characters and holds over 90 percent of
  its text
- a longer one with more than four links, averaging under 100 characters,
  that hold over 90 percent of its text, unless each link stands alone in a
  paragraph of its own

A div or list that holds an image and one link, or an image and links with no
text, stays: a linked figure, its caption, a gallery. A paragraph is not
tested for its links. A block that holds the `h1`, a single article or half
the text stays.

The named blocks and the blocks of links go in passes: the furniture names,
the comment sections, then the link test twice. A pass drops nothing when it
would leave less than a seventh of the text the main content held before the
first. The names and the link-density test come from
[Trafilatura](https://github.com/adbar/trafilatura).

Send `"onlyMainContent": false` to get the whole page. `excludeTags` drops its
elements first. With `includeTags`, the elements it matches are the kept
part, whatever they are: a `nav`, a `footer` or the `body` itself.
`onlyMainContent` drops menus and the like from inside them. The furniture
names and the link test apply to the main content rynocrawl picks,
never to the elements `includeTags` names.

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
| `injection` | The prompt-injection rules the page and a model's output tripped, as [Prompt-injection screening](#prompt-injection-screening) describes |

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

A page still walled after the challenge wait answers HTTP 200 with the wall's
own text. Its `warning` starts with "the page is still a bot wall" and says how
long the service now leaves the site alone. A page that answers 403, 429 or 503
and does not say it is a wall is treated as one all the same. Its `warning`
starts with "the page still reads as blocked", since the text may be the site's
own error page. On a service with `HANDOFF_PORT`, the warning also says when a
browser session can still load the site to
[hand it to a person](configuration.md#the-grace-on-a-walled-site). It does not
for a plain 429 or 503.

### Files

- A PDF is read from the response's own bytes, in the same load. `markdown`
  holds its text, `html` and `rawHtml` are `""`, and `links` is empty. Its
  metadata holds `numPages`, and its `title`, `author` and `description` when
  the PDF has them. A PDF with no text layer, such as a scan, comes back empty
  with a warning.
- A JSON, plain-text, XML or feed response comes back as its own text, in
  `markdown`, `html` and `rawHtml`. `links` is empty. The text is decoded by
  the charset its `Content-Type` names, with a latin-1 or ASCII name read as
  windows-1252, as a browser reads it. A response that names no charset, or
  one that is no web encoding, is read as UTF-8. The encoding in an XML
  declaration is not read.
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
- Every `$ref` in a schema starts with `#` and points inside it, such as
  `#/$defs/item`. A `$ref` to anything else is a 400. The service fetches no
  schema from anywhere.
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
- The page's Markdown as an unattended caller gets it, whoever asked: what
  trips a prompt-injection rule is cut first. The model reads with nobody
  watching.
- At most `EXTRACT_MAX_CHARS` of it, cut at the end of a line. The `warning`
  then says how much the model was given.
- The page inside a block that opens and closes with a marker drawn at random
  for each call. A page cannot close the block, since it cannot know the
  marker. The system message says the block is data.
- With a schema, `response_format` asks for that schema with `strict` off.
  A provider that enforces strict mode refuses a schema that leaves out
  `"additionalProperties": false` or any property from `required`, and the
  reply is checked against the schema here. With a prompt alone it asks for a
  JSON object. `summary` asks, in strict mode, for an object whose one key,
  `summary`, is a string. `temperature` is 0.
- No tools. A tool call in the model's reply is ignored.

The reply must be JSON and match its schema. `NaN`, `Infinity` and a number
too large for a 64-bit float are not JSON. Every string and every key in it
is then scanned with the page's prompt-injection rules, as
[Prompt-injection screening](#prompt-injection-screening) describes.

One call runs at a time. The next waits its turn. The calls come out of the
request's `timeout`, as the schema's check and the load do. Each has `EXTRACT_TIMEOUT_S` at most.
Give a scrape that asks for `json` or `summary` a `timeout` that leaves
the model time after the load.

| Case | Answer |
|---|---|
| `EXTRACT_URL` is not set | 400, naming `EXTRACT_URL` |
| `EXTRACT_PER_MINUTE` or `EXTRACT_PER_HOUR` has no room for the scrape's calls | 429 `EXTRACT_RATE_LIMITED`, before the page loads |
| The model cannot be reached, or answers an error | 502 `EXTRACT_FAILED`, with the error or the status |
| The answer is no chat completion, the reply is cut off or empty, or the model declined | 502 `EXTRACT_FAILED`, saying which |
| The reply is not JSON, holds `NaN` or `Infinity`, or does not match the schema | 502 `EXTRACT_FAILED`, saying which part of the schema it fails |
| `EXTRACT_TIMEOUT_S` or the request's `timeout` passes | 504 `EXTRACT_TIMEOUT` |
| The page did not load, as for a 429, 502 or 504 in `metadata.statusCode` | HTTP 200, with that document and a `warning` |
| The page is still a bot wall, or its site answered 400 or above | HTTP 200, with that document and a `warning` that says why. No call is made |

A failed call fails the whole request. A caller that asked for `json` gets
JSON or an error it can act on. A 502 never quotes the model's reply. When
the model's API answers an error, the 502 carries the first line of its
message, unless that line trips a prompt-injection rule.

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
| `timeout` | none | Milliseconds the whole map may take, up to `MAP_MAX_S`. The start page's load may use all of it |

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
  `MAP_MAX_S`, 100 seconds by default, its start page included. A `timeout`
  shortens that. The start page's load has 30 seconds, or the map's
  `timeout` when it has one.
- The `warning` says when map stopped at its limit, when it left sitemaps
  unread to keep its loads down, and when its start page gave no links because
  its load failed or the site answered with an error.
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
  holds the pages loaded so far, and its `warning` quotes the pattern. A
  worker that cannot run them stops the crawl the same way, and the `warning`
  says so.
- A crawl runs for at most `CRAWL_MAX_S`, 300 seconds by default. A load or a
  run of the patterns still going then is stopped, and the reply holds the
  pages loaded before it. A crawl also stops at the second page in a row that
  its site did not answer (502 or 504).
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
- The json format's schema is checked as the request arrives, in a worker
  process, within the same deadline. A check the deadline cuts short is a 504
  `EXTRACT_TIMEOUT`. One past 5 seconds with time to spare is a 400.
- The model's calls for `json` and `summary` come after the load, within the
  same deadline. Each call also ends at `EXTRACT_TIMEOUT_S`. One the deadline
  cuts short is a 504 `EXTRACT_TIMEOUT`.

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
| 401 | `UNAUTHORIZED` | With `API_KEYS` set, the request brings no key it holds |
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
| 429 | `EXTRACT_RATE_LIMITED` | The model's calls a minute or an hour are used up, or held by scrapes in progress |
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
host only when it is a plain DNS name that reads as no instruction. Otherwise
it says "a site".

With `API_KEYS` set, the gate checks the key first. A request without a key
it holds is a 401, whatever else is wrong with it. A path the API does not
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
api refused POST /v2/map from 192.0.2.10: 401 UNAUTHORIZED: the API key is wrong [an unknown key]
```

- The path is as the request line sent it: still percent-encoded, without its
  query, and at most 100 characters. An encoded line break in it stays `%0A`.
- A 400's line names each problem by its field and code. It never quotes what
  the caller sent.
- A caller that repeats a refusal writes one line a minute, and the next line
  counts the repeats. For the gate's 403 and 415 codes, that minute is shared
  by every caller. A 401's minute is each caller's own, for each reason. The
  log remembers at most 4096 pairs of caller and refusal, and forgets the
  oldest past that.
- A 401's line ends with the reason in brackets: `no Authorization header`,
  `more than one Authorization header`, `not a Bearer key`, `an empty key` or
  `an unknown key`. It holds nothing of the header.
- A request that aiohttp's parser refuses, such as one with a control byte
  in a header, is a 400 that never reaches the gate. Its error line,
  `Error handling request from <address>: <error> 400 <reason>`, quotes
  nothing of the request.
- `SEARCH_RATE_LIMITED`, `SCRAPE_FAILED` and a crawl's first-page 429 write
  lines of their own.
- `SCRAPE_FAILED`'s line, `api scrape failed`, and map's `api map could not
  read` line end with the browser's error as one word of at most 100
  characters, such as `Page.goto:/NS_ERROR_CONNECTION_REFUSED`.
- A host the Guard refuses during a load, for the page or for one of its
  requests, writes an info line, `api load refused: <why>`, once in each load.

Each call to the json and summary formats' model writes one info line:

```
extract format=json model=qwen3-8b result=made status=200 sent=48211 received=164 ms=5310
```

`result` is `made`, `failed` (the model was not reached or answered an
error), `invalid` (the answer was no usable reply, or the reply was not JSON
or did not match), `timeout` or `cancelled` (the caller hung up). `sent` and
`received` are the sizes of the request's body and the answer's. The line
never holds the page, the prompt or the reply.

## GET /

`GET /` reports the service's state. It answers 503 with `"status":
"unhealthy"` and the reason in `error` when the browser cannot start. It takes
no key, whatever `API_KEYS` holds.

With `API_KEYS` set, a request without a key it holds gets `service`,
`status`, `version`, `limits` and `search` alone. It writes no log line. The
other fields say what the service is doing for the callers with keys. A
request with a key gets every field. So does every request when `API_KEYS` is
not set.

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

A model's output for `json` and `summary` is scanned too, since the model
wrote it from the page. Every string in it, at any depth, and every key goes
through the page's rules. A key, and a string with no whitespace such as a
URL, is also read percent-decoded and as its words, split at punctuation,
underscores and camelCase. The keys and strings are then read again, joined
in document order, as a page's lines are rejoined. A phrase split across
values, list items, or a key and its value is found there. What trips one is
reported in `metadata.injection` under `json` or `summary`. The `warning`
names it. For a caller in `UNATTENDED_CALLERS`, a string that trips one
becomes the marker. An entry whose key trips one is removed. A phrase found
joined takes every string and key from its first word to its last. The output
may then no longer match the schema.

The model itself is given the cut page, whoever asked, inside a block it is
told holds data. The rules match phrasings they know. An instruction on a page
that is reworded past them reaches the model, as it reaches a reader of the
Markdown. The model has no tools. All it can do with such an instruction is
write in its reply. That reply is scanned before the caller reads it.

## Firecrawl compatibility

The `/v2` API takes the field names and gives the replies of the part of
Firecrawl's v2 API that agents use to read the web. Request and response
fields were tested against self-hosted Firecrawl 2.11.900 and `firecrawl-py`
4.17.0.

- `firecrawl-py`'s `scrape()`, `search()` and `map()`, and Open WebUI's
  Firecrawl loader, work with rynocrawl once they point at it. Both send what
  [the gate](#what-a-caller-sends) asks for. Their API key arrives as `Authorization: Bearer <key>`. Without
  `API_KEYS`, the API does not read it. Any value works. With `API_KEYS`,
  give each client a key of its own.
- `firecrawl-py`'s `crawl()` and `start_crawl()` do not work. They send
  `regexOnFullURL`, which the API refuses as an unrecognized key before it
  loads a page. The SDK also expects a job's `id` in the reply, to poll. Post
  to [`/v2/crawl`](#crawl) instead.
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
