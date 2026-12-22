"""The class and id names that mark page furniture and content containers, and the
thresholds of the link-density test, from Trafilatura 2.4.0.

The lists and thresholds below are copied from Trafilatura 2.4.0: the names from
trafilatura/xpaths.py, the thresholds from trafilatura/htmlprocessing.py and
trafilatura/utils.py. The functions at the end of this module carry Trafilatura's
tests over to BeautifulSoup: the conditions of its XPath expressions, and
link_density_test() with the conditions delete_by_link_density() adds to it.
Trafilatura is

    Copyright 2019-present, Adrien Barbaresi
    Licensed under the Apache License, Version 2.0

The licence's text is in trafilatura-LICENSE.txt beside this file. conversion.py
decides where the tests apply and what guards them.

What was changed:

- Trafilatura joins the lists into XPath expressions for lxml. Here they are
  joined into Python regular expressions, tested against an element's class,
  its names joined with single spaces, and against its id.
- The exact names that Trafilatura's XPath expressions compare with are written
  out as sets of (attribute, value) pairs.
- BODY_XPATH's second and fifth expressions, the first article and the first
  main element, are left to rynocrawl's own pick in conversion.main_of().
- The link-density test measures text with BeautifulSoup. It reads the a
  elements, and an element's next sibling and children as tags.
- The link-density test is for div and list elements. Trafilatura also tests
  paragraphs, and drops one made of links. rynocrawl keeps such a paragraph.
  The paragraph's thresholds are not copied.
- Trafilatura's link-density test passes over any element that holds an
  image. Here it passes over a div or list that holds an image and one link,
  or an image and only links with no text: a linked figure with its caption,
  or a gallery. A row of teaser cards, each an image and a linked headline,
  is still tested.
- A short element whose links are mostly short goes only when its links hold
  over half its text. Trafilatura's share is 2 percent. A list of ingredients
  or install steps with two linked words is content.
- The backtracking test, for a short div with several children, passes over a
  div that holds a paragraph. A short answer of three paragraphs and a link
  is content.
- Trafilatura tests the furniture names on every span and p. rynocrawl passes
  over a span or p inside a paragraph, and a span with text beside it. Such a
  name ("menuselection", "author", "timestamp") marks words in a sentence.
- The teaser name comes from TEASER_DISCARD_XPATH and is joined into the
  furniture patterns. The comment-section names come from
  REMOVE_COMMENTS_XPATH.
- "expand" is left out of the furniture class pattern. An expandable block holds
  content a reader may open.
- The bare "cookie" name is not copied. rynocrawl's banner rule drops consent
  banners.
- The names Trafilatura reads as hidden content are not copied. rynocrawl reads
  what is hidden from the browser's marks.
- The lists drop the leading underscore of their names. The thresholds keep
  their values under new names, all but LINK_SHORT_SHARE.
"""

import re

# Containers that hold the content, from BODY_XPATH. conversion.HINTS tries them in order.
ARTICLE_CONTENT_ID_TOKENS = (
    "(?:entry|article|art)-content",
    "article__content",
    "article(?:-|__)?body",
    "articleBody",
    "body-text",
)
ARTICLE_CONTENT_CLASS_TOKENS = (
    "post[-_]text",
    "post-body",
    "post-?entry",
    "post[-_]?content",
    "postContent",
    "post_inner_wrapper",
    "article-?text",
    "articleText",
    "(?:entry|page|text|article|art)-content",
    "article__content",
    "article(?:-|__)?body",
    "articleBody",
    "ArticleContent",
    "body-text",
    "article__container",
)
STORY_ID_TOKENS = ("^primary", "story-body")
STORY_CLASS_TOKENS = (
    "^article ",
    "post-bodycopy",
    "story-?content",
    "(?:theme|blog|section|single)-content",
    "single-post",
    "main-column",
    "wpb_text_column",
    "story-body",
    "field-body",
)
MAIN_CONTENT_ID_TOKENS = ("content-main", "content-body", "contentBody")
MAIN_CONTENT_CLASS_TOKENS = ("content[-_]main", "content(?:-|__)body")

# Page furniture, from OVERALL_DISCARD_XPATH.
SHARE_SOCIAL_ID_CLASS_TOKENS = ("^shar", "social", "viral")
NEWSLETTER_ID_CLASS_TOKENS = ("newsletter", "syndication")
TAGS_ID_CLASS_TOKENS = ("tags",)
UI_CHROME_ID_CLASS_TOKENS = ("sidebar", "banner", "bread-?crumb", "button")
AUTHOR_ID_CLASS_TOKENS = ("author",)
LEGACY_SITE_ID_TOKENS = ("^(?:jp-|dpsp-content)", "bmdh")
FOOTER_ID_TOKENS = ("footer", "Footer")
SHARE_ID_TOKENS = ("share", "Share")
NAV_ID_TOKENS = ("nav", "Nav", "menu")
RELATED_ID_TOKENS = ("related",)
UI_CHROME_ID_TOKENS = ("message-container",)
PAYWALL_ID_TOKENS = ("premium",)
AD_ID_TOKENS = ("^ad-",)
NAV_CLASS_TOKENS = ("^(?:nav|post-nav|ZendeskForm)", "subnav", "avigation", "navbar", "navbox", "menu", "bar")
AD_CLASS_TOKENS = (
    " ad ",
    "-ad-",
    "(?:^| )ad-",
    "dfp[Aa]d",
    "outbrain",
    "taboola",
    "criteo",
    "paid-?content",
    "widget",
)
FOOTER_CLASS_TOKENS = ("footer", "Footer")
AUTHOR_CLASS_TOKENS = ("byline", "Byline")
SHARE_CLASS_TOKENS = ("share-", "sociable", "embedded", "embed")
TAGS_CLASS_TOKENS = ("tag-list",)
CONSENT_CLASS_TOKENS = ("consent", "modal-content", "permission")
RELATED_CLASS_TOKENS = ("elated", "next-", "-stories", "most-popular", "more-on")
UI_META_CLASS_TOKENS = (
    "meta",
    "rating",
    "attachment",
    "timestamp",
    "user-info",
    "user-profile",
    "-icon",
    "article-infos",
    "message-container",
    "slide",
    "viewport",
    "overlay",
)
MISC_CLASS_TOKENS = ("options", "expand", "obfuscated", "blurred")
LEGACY_SITE_CLASS_TOKENS = ("mol-factbox", "yin", "zlylin", "nfoline")

# From TEASER_DISCARD_XPATH, which reads it with T in either case.
TEASER_TOKENS = ("[Tt]easer",)

# Comment sections, from REMOVE_COMMENTS_XPATH.
COMMENTS_ID = "[Cc]omment(?!ary)|comol"
COMMENTS_CLASS = "^[Cc]omment(?!ary)|(?:article|post)-comments"
COMMENTS_ID_EXTRA = ("disqus_thread", "dsq-comments")

# The link-density test, from link_density_test() and LINK_FARM_RATIO.
LINK_ONE_CHARS = 100  # one link longer than this
LINK_ONE_SHARE = 0.9  # holding more than this share of the text
LINK_LIMIT_LAST = 300  # an element shorter than this, last among its siblings
LINK_LIMIT = 100  # an element shorter than this, followed by another
LINK_RATIO = 0.8  # link text over this share of a short element's text
LINK_SHORT_CHARS = 10  # a link this short or shorter is a short link
LINK_SHORT_RATIO = 0.8  # short links over this share of its links
LINK_SHORT_SHARE = 0.5  # with link text over this share of its text (Trafilatura's is 0.02)
LINK_BACKTRACK_CHILDREN = 3  # a short div with links and this many children
LINK_BACKTRACK_CHARS = 100  # and less text than this
LINK_FARM_MIN_LINKS = 4  # a longer element with more links than this
LINK_FARM_RATIO = 0.9  # whose links hold over this share of its text
LINK_FARM_MAX_AVG = 100  # and whose links average fewer characters than this


def alt(tokens):
    """The tokens as one pattern. An empty group would match every name."""
    if not tokens:
        raise ValueError("an empty token group would match every name")
    return re.compile("|".join(tokens))


# Left out of the furniture class pattern, as the module's docstring says.
LEFT_OUT = frozenset({"expand"})

ARTICLE_CONTENT_ID = alt(ARTICLE_CONTENT_ID_TOKENS)
ARTICLE_CONTENT_CLASS = alt(ARTICLE_CONTENT_CLASS_TOKENS)
ARTICLE_CONTENT_EXACT = frozenset(
    {("class", "post"), ("class", "entry"), ("itemprop", "articleBody"), ("id", "articleContent")}
)
STORY_ID = alt(STORY_ID_TOKENS)
STORY_CLASS = alt(STORY_CLASS_TOKENS)
STORY_CLASS_ANY_CASE = re.compile("fulltext", re.I)
STORY_EXACT = frozenset(
    {
        ("role", "article"),
        ("id", "article"),
        ("id", "story"),
        ("class", "postarea"),
        ("class", "art-postcontent"),
        ("class", "text"),
        ("class", "cell"),
        ("class", "story"),
    }
)
# Trafilatura lowers the first letters of main-content and page-content alone.
MAIN_CONTENT_ID = alt((*MAIN_CONTENT_ID_TOKENS, "[Mm]ain-[Cc]ontent"))
MAIN_CONTENT_CLASS = alt((*MAIN_CONTENT_CLASS_TOKENS, "[Mm]ain-[Cc]ontent", "[Pp]age-[Cc]ontent"))
MAIN_CONTENT_EXACT = frozenset({("id", "content"), ("class", "content")})

FURNITURE_BOTH = (
    SHARE_SOCIAL_ID_CLASS_TOKENS
    + NEWSLETTER_ID_CLASS_TOKENS
    + TAGS_ID_CLASS_TOKENS
    + UI_CHROME_ID_CLASS_TOKENS
    + AUTHOR_ID_CLASS_TOKENS
)
FURNITURE_ID = alt(
    FURNITURE_BOTH
    + LEGACY_SITE_ID_TOKENS
    + FOOTER_ID_TOKENS
    + SHARE_ID_TOKENS
    + NAV_ID_TOKENS
    + RELATED_ID_TOKENS
    + UI_CHROME_ID_TOKENS
    + PAYWALL_ID_TOKENS
    + AD_ID_TOKENS
    + TEASER_TOKENS
)
FURNITURE_CLASS = alt(
    tuple(
        t
        for t in FURNITURE_BOTH
        + NAV_CLASS_TOKENS
        + AD_CLASS_TOKENS
        + FOOTER_CLASS_TOKENS
        + AUTHOR_CLASS_TOKENS
        + SHARE_CLASS_TOKENS
        + TAGS_CLASS_TOKENS
        + CONSENT_CLASS_TOKENS
        + RELATED_CLASS_TOKENS
        + UI_META_CLASS_TOKENS
        + MISC_CLASS_TOKENS
        + LEGACY_SITE_CLASS_TOKENS
        + TEASER_TOKENS
        if t not in LEFT_OUT
    )
)
# The elements Trafilatura tests the furniture names on: div, lists and their items,
# p, section and span. It tests the comment names on div, lists, section and details.
FURNITURE_TAGS = ("div", "li", "ul", "ol", "dl", "p", "section", "span")
COMMENTS_TAGS = ("div", "ul", "ol", "dl", "section", "details")
COMMENTS_ID_NAMES = re.compile("^(?:%s)" % "|".join((COMMENTS_ID, *COMMENTS_ID_EXTRA)))
COMMENTS_CLASS_NAMES = re.compile(COMMENTS_CLASS)


def names(el):
    """An element's class, its names joined with single spaces, and its id."""
    ident = el.get("id")
    return " ".join(el.get("class") or []), ident if isinstance(ident, str) else ""


def exact(el, pairs):
    """True when an (attribute, value) pair is the element's own, whole value."""
    for name, value in pairs:
        have = el.get(name)
        if (" ".join(have) if isinstance(have, list) else have) == value:
            return True
    return False


def article_body(el):
    """BODY_XPATH's first expression: a container named as an article's body."""
    cls, ident = names(el)
    return (
        exact(el, ARTICLE_CONTENT_EXACT)
        or bool(ident and ARTICLE_CONTENT_ID.search(ident))
        or bool(cls and ARTICLE_CONTENT_CLASS.search(cls))
    )


def story_body(el):
    """BODY_XPATH's third expression: a container named as a story or a post."""
    cls, ident = names(el)
    return (
        exact(el, STORY_EXACT)
        or bool(ident and STORY_ID.search(ident))
        or bool(cls and (STORY_CLASS_ANY_CASE.search(cls) or STORY_CLASS.search(cls)))
    )


def content_body(el):
    """BODY_XPATH's fourth expression: a container named as the page's content."""
    cls, ident = names(el)
    return (
        exact(el, MAIN_CONTENT_EXACT)
        or bool(ident and MAIN_CONTENT_ID.search(ident))
        or bool(cls and MAIN_CONTENT_CLASS.search(cls))
    )


def furniture_named(cls, ident):
    """OVERALL_DISCARD_XPATH's and TEASER_DISCARD_XPATH's names, for a class and an id."""
    return bool((cls and FURNITURE_CLASS.search(cls)) or (ident and FURNITURE_ID.search(ident)))


def comments_named(cls, ident):
    """REMOVE_COMMENTS_XPATH's names, for a class and an id."""
    return bool((ident and COMMENTS_ID_NAMES.search(ident)) or (cls and COMMENTS_CLASS_NAMES.search(cls)))


def trimmed(el):
    return " ".join(el.get_text(" ").split())


def listing(anchors):
    """True when every link stands alone in its own paragraph: a document listing."""
    return all(
        a.parent is not None and a.parent.name == "p" and len(a.parent.find_all("a")) <= 1 for a in anchors
    )


def short_heavy(el, size, texts, backtrack):
    """link_density_test() for an element shorter than its limit. Short links go when
    they hold over LINK_SHORT_SHARE of the text, and backtracking passes over a div
    that holds a paragraph (What was changed, above)."""
    if not texts:
        return True
    linked = sum(map(len, texts))
    short = sum(1 for t in texts if len(t) < LINK_SHORT_CHARS)
    return (
        linked > size * LINK_RATIO
        or (len(texts) > 1 and short / len(texts) > LINK_SHORT_RATIO and linked > size * LINK_SHORT_SHARE)
        or (
            backtrack
            and el.find("p") is None
            and len(el.find_all(True, recursive=False)) >= LINK_BACKTRACK_CHILDREN
            and size < LINK_BACKTRACK_CHARS
        )
    )


def link_heavy(el, backtrack):
    """True for a div or a list made mostly of links: a list of other stories, a row
    of tags. backtrack adds the test Trafilatura gives a div: a short one with links
    and several children. One that holds an image and one link, or an image and only
    links with no text, is a linked figure or a gallery, and stays."""
    anchors = el.find_all("a")
    if not anchors:
        return False
    texts = [t for t in (trimmed(a) for a in anchors) if t]
    if el.find("img") is not None and (len(anchors) == 1 or not texts):
        return False
    size = len(trimmed(el))
    if (
        len(anchors) == 1
        and texts
        and len(texts[0]) > LINK_ONE_CHARS
        and len(texts[0]) > size * LINK_ONE_SHARE
    ):
        return True
    limit = LINK_LIMIT_LAST if el.find_next_sibling() is None else LINK_LIMIT
    if size < limit:
        return short_heavy(el, size, texts, backtrack)
    linked = sum(map(len, texts))
    return (
        len(anchors) > LINK_FARM_MIN_LINKS
        and linked > size * LINK_FARM_RATIO
        and linked < LINK_FARM_MAX_AVG * len(texts)
        and not listing(anchors)
    )
