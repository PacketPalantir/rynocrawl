"""The class and id names that mark page furniture and content containers, and the
thresholds of the link-density test, from Trafilatura 2.4.0.

The content containers' names and the thresholds are copied from Trafilatura
2.4.0: the names from trafilatura/xpaths.py, the thresholds from
trafilatura/htmlprocessing.py and trafilatura/utils.py. The names of page furniture
and comment sections are written from its lists as whole-word patterns, and match a
different set of names. The functions at the end of this module carry Trafilatura's
tests over to BeautifulSoup: the conditions of its XPath expressions, and
link_density_test() with the conditions delete_by_link_density() adds to it.
Trafilatura is

    Copyright 2019-present, Adrien Barbaresi
    Licensed under the Apache License, Version 2.0

The licence's text is in trafilatura-LICENSE.txt beside this file. conversion.py
decides where the tests apply and what guards them.

What was changed:

- Trafilatura joins the lists into XPath expressions for lxml. Here they are
  joined into Python regular expressions. A content container's are tested
  against the element's class, its names joined with single spaces, and against
  its id.
- Trafilatura finds most furniture names anywhere in a class or an id, and a few
  at its start. Here each is matched as a word of one name (words_of). As a substring, "author" would drop
  the section "authorization-keys", "rating" would drop "operating-systems" and
  "yin" would drop "verifying". Compounds such as "sharebar" are listed.
- The words after "has", "with", "without", "no", "not" or "hide" in a name are
  not read, and a name with punctuation other than "-" and "_" matches nothing.
  Neither is a part of a name that a build tool generated (GENERATED).
- Most furniture names are matched in a class and in an id alike. Trafilatura
  matches "jp-", "dpsp-content" and "bmdh" in an id alone, and "byline",
  "sociable", "most-popular" and "more-on" in a class alone.
- "read next", "up next" and "watch next" are added. "tag-list" is left out.
- "options" and "permission" are left out, and "next-" and "-stories" are
  matched only in names such as "next-post" and "related-stories". Each is also
  what a documentation page calls its own sections.
- The exact names that Trafilatura's XPath expressions compare with are written
  out as sets of (attribute, value) pairs.
- BODY_XPATH's second and fifth expressions, the first article and the first
  main element, are left to rynocrawl's own pick in conversion.main_of(). It
  does not read the fifth's other names, a class, id or role that starts with
  "main".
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
- The test for mostly short links drops a short element only when its links hold
  over half its text. Trafilatura's share is 2 percent. A list of ingredients
  or install steps with two linked words is content. The backtracking test can
  still drop a div with less.
- The backtracking test, for a short div with several children, passes over a
  div that holds a paragraph. A short answer of three paragraphs and a link
  is content.
- Trafilatura tests the furniture names on every span and p. rynocrawl passes
  over a span or p inside a paragraph, and a span with text beside it. Such a
  name ("menuselection", "author", "timestamp") marks words in a sentence.
- The teaser name comes from TEASER_DISCARD_XPATH and is joined into the
  furniture patterns. The comment-section names come from
  REMOVE_COMMENTS_XPATH.
- "expand" is left out. An expandable block holds content a reader may open.
- "embed" is left out. An embedded post or quote is part of the story.
- "cookie", "consent" and "modal-content" are left out. conversion.banner() and
  CHROME_PARTS decide those.
- The link-density test does not count a heading's permalink. GitHub and
  Starlight write a div that holds a heading and its permalink, a link with no
  text. The test would drop that div as a block of links.
- The names in OVERALL_DISCARD_XPATH's second expression, for hidden content,
  messages and reply boxes, are not copied. rynocrawl reads what is hidden from
  the browser's marks.
- The thresholds keep their values under new names, all but LINK_SHORT_SHARE.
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

# Page furniture, from OVERALL_DISCARD_XPATH and TEASER_DISCARD_XPATH, as words of a class
# or an id (words_of).
FURNITURE_WORDS = (
    # Sharing and sign-up.
    r"social\w*|sociable|viral|newsletters?|syndication",
    r"share|shar(?:e|ing) ?(?:bar|box|boxes|buttons?|daddy|icons?|links?|menu|this|through|tools?)",
    # Navigation.
    r"\w*nav|navs|navigation|\w*navbar|navbox|\w*menus?|menubar|bread ?crumbs?|\w*buttons?",
    r"\w*footer|\w*sidebar$|message container",
    # Bylines and tags.
    r"authors?|bylines?|tags",
    # Other pages and stories.
    r"related\w*|\w*teasers?|(?:read|up|watch) next",
    r"(?:next|prev|previous) (?:post|article|story|page|entry|video|prev|previous|next)",
    r"(?:more|related|recommended|top|other|latest|popular|trending) stories|most popular|more on",
    # Advertising. "ad-hoc" is no advertisement.
    r"ads?(?! hoc)|\w*banners?",
    # Names of single sites and plugins.
    r"^jp \w+|dpsp content|bmdh",
)
# Names that mark furniture in a class. As an id, each is more often a section's subject.
FURNITURE_CLASS_WORDS = (
    r"bar|(?:share|social|tool|top|bottom|title|action|control|status|head|left|right)bar",
    r"meta|metadata|ratings?|timestamps?|attachments?|article infos|user (?:info|profile)",
    r"icons?$|slide\w*|\w*slider|viewport|overlays?|obfuscated|blurred",
    r"dfp|outbrain|taboola|criteo|paid content|widgets?",
    r"zendesk form|mol factbox|yin|zlylin|nfoline",
)
FURNITURE_ID_WORDS = ("premium",)

# Comment sections, from REMOVE_COMMENTS_XPATH, as words a name starts with.
COMMENTS_WORDS = (r"comment(?!ary|ing|ed)\w*|comol|(?:article|post) comments|disqus thread|dsq comments",)

# The link-density test, from link_density_test() and LINK_FARM_RATIO.
LINK_ONE_CHARS = 100  # one link longer than this
LINK_ONE_SHARE = 0.9  # holding more than this share of the text
LINK_LIMIT_LAST = 300  # an element shorter than this, last among its siblings
LINK_LIMIT = 100  # an element shorter than this, followed by another
LINK_RATIO = 0.8  # link text over this share of a short element's text
LINK_SHORT_CHARS = 10  # a link with fewer characters than this is a short link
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


def whole_words(patterns):
    return re.compile(r"\b(?:%s)\b" % "|".join(patterns))


FURNITURE_CLASS = whole_words(FURNITURE_WORDS + FURNITURE_CLASS_WORDS)
FURNITURE_ID = whole_words(FURNITURE_WORDS + FURNITURE_ID_WORDS)
# The elements Trafilatura tests the furniture names on: div, lists and their items,
# p, section and span. It tests the comment names on div, lists, section and details.
FURNITURE_TAGS = ("div", "li", "ul", "ol", "dl", "p", "section", "span")
COMMENTS_TAGS = ("div", "ul", "ol", "dl", "section", "details")
COMMENTS_NAME = whole_words(COMMENTS_WORDS)


# Where camelCase starts a word.
CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
WORD = re.compile(r"[^\W\d_]+")
ALNUM = re.compile(r"[^\W_]")
# The part of a name that a build tool generated, whose letters spell a word by chance: one
# in which a letter follows a digit, as in "css-7ad3kq", and the five characters CSS
# modules end a name with, as in "Card_body__AdDBj", when a capital is among the last four.
GENERATED = re.compile(r"[^\W_]*\d[^\W\d_][^\W_]*|(?<=__)(?=.+[A-Z])[\w-]{5}$")
PLAIN_NAME = re.compile(r"[\w-]+")
# "with-icon" and "no-sidebar" say how a block is laid out. The words after these say
# nothing of what it is.
MODIFIER = re.compile(r"\b(?:has|with|without|no|not|hide)\b.*")


def words_of(name):
    """A class or id name as its words, in lower case with single spaces between them, less
    the parts a build tool generated. ""
    for a name with punctuation other than "-" and "_": a utility class such as
    "[&_button]:p-2", or an API's id such as "method.share" and "getAuthor(int)"."""
    if not PLAIN_NAME.fullmatch(name):
        return ""
    written = GENERATED.sub(" ", name)
    return MODIFIER.sub("", " ".join(WORD.findall(CAMEL.sub(" ", written))).lower())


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


def furniture_named(name, is_id):
    """Whether one class name, or an id, names page furniture."""
    return bool((FURNITURE_ID if is_id else FURNITURE_CLASS).search(words_of(name)))


def comment_names(el):
    """The first class of el, and its id, that name a comment section. REMOVE_COMMENTS_XPATH
    asks that the class attribute start with the name. A forge writes each post of an
    issue as "timeline-item comment", and the post is the page's content."""
    first = (el.get("class") or [])[:1]
    ident = el.get("id")
    return [n for n in (*first, ident) if isinstance(n, str) and COMMENTS_NAME.match(words_of(n))]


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


def permalink(a):
    """Whether a link is a heading's anchor: it has a fragment, and no letter or digit."""
    href = a.get("href") or ""
    return "#" in href.rstrip("#") and not ALNUM.search(a.get_text())


def link_heavy(el, backtrack):
    """True for a div or a list made mostly of links: a list of other stories, a row
    of tags. backtrack adds the test Trafilatura gives a div: a short one with links
    and several children. One that holds an image and one link, or an image and only
    links with no text, is a linked figure or a gallery, and stays."""
    anchors = [a for a in el.find_all("a") if not permalink(a)]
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
