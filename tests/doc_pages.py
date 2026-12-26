"""Documentation pages in the markup the common generators emit, for content_test.py.

PAGES holds (generator, HTML, what the default scrape must keep, what it must drop). The
section titles are ordinary documentation subjects that are also names of page furniture:
comments, menus, sharing, cookies. The markup is each generator's own: its containers, its
heading anchors, its notes, its code blocks and the menus around them.
"""

TEXT = "The scheduler reads its queue in order and hands each job to the first worker that is free. "

# Section titles whose slug holds a furniture name.
TITLES = (
    "Sharing state between processes",
    "Authorization keys",
    "Comments",
    "Related modules",
    "Menus",
    "Buttons",
    "Unavailable platforms",
    "Navigation",
    "Author guidelines",
    "Social auth",
    "Tags",
    "Metadata",
    "Ad hoc commands",
    "Cookies",
    "Consent",
    "Breadcrumbs",
    "Footer",
    "Popup windows",
    "Sidebar",
)


def slug(title):
    return title.lower().replace(" ", "-")


def said(title):
    """The one sentence of a title's section that no other section has."""
    return "This part covers %s in full." % title.lower()


def prose(title):
    return "<p>%s</p><p>%s</p>" % (said(title), TEXT)


def page(title, body, head=""):
    return "<!DOCTYPE html><html lang='en'><head><title>%s</title>%s</head>%s</html>" % (title, head, body)


KEPT = tuple(x for t in TITLES for x in (t, said(t)))


def sphinx():
    def section(title):
        return (
            "<section id='%s'><h2>%s<a class='headerlink' href='#%s' title='Link to this heading'>¶</a>"
            "</h2>"
            "%s</section>" % (slug(title), title, slug(title), prose(title))
        )

    body = (
        "<body><div class='related' role='navigation' aria-label='Related'><h3>Navigation</h3><ul>"
        "<li class='right'><a href='genindex.html' title='General Index' accesskey='I'>index</a></li>"
        "<li class='right'><a href='x.html' title='next'>next chapter</a> |</li></ul></div>"
        "<div class='document'><div class='documentwrapper'><div class='bodywrapper'>"
        "<div class='body' role='main'><section id='module-jobs'><span id='jobs'></span>"
        "<h1>jobs: a queue of jobs<a class='headerlink' href='#module-jobs'>¶</a></h1>"
        "<p>" + TEXT * 2 + "</p>"
        "<div class='admonition note'><p class='admonition-title'>Note</p><p>Needs Python 3.13.</p></div>"
        "<div class='highlight-python3 notranslate'><div class='highlight'><pre><span></span>"
        "<span class='kn'>import</span> <span class='nn'>jobs</span>\n<span class='c1'># a comment</span>\n"
        "    <span class='n'>jobs</span><span class='o'>.</span><span class='n'>run</span>()\n</pre>"
        "</div></div>"
        "<aside class='topic'><p class='topic-title'>Background</p><p>The queue is a heap.</p></aside>"
        "<dl class='py function'><dt class='sig sig-object py' id='jobs.share'><span class='sig-name"
        " descname'>"
        "<span class='pre'>share</span></span>(<em class='sig-param'>state</em>)</dt><dd><p>Shares the"
        " state.</p>"
        "<dl class='field-list simple'><dt class='field-odd'>Returns</dt><dd class='field-odd'>"
        "<p>the shared handle</p></dd></dl></dd></dl>"
        + "".join(section(t) for t in TITLES)
        + "<aside class='footnote-list brackets'><aside class='footnote brackets' id='id2'"
        " role='doc-footnote'>"
        "<span class='label'><span class='fn-bracket'>[</span><a role='doc-backlink' href='#id1'>1</a>"
        "<span class='fn-bracket'>]</span></span><p>Since release 3 only.</p></aside></aside>"
        "</section></div></div></div>"
        "<div class='sphinxsidebar' role='navigation' aria-label='Main'><div class='sphinxsidebarwrapper'>"
        "<h3><a href='index.html'>Table of Contents</a></h3><ul><li><a href='#'>jobs</a></li></ul>"
        "<div role='note' aria-label='source link'><h3>This Page</h3><ul class='this-page-menu'>"
        "<li><a href='_sources/jobs.txt' rel='nofollow'>Show Source</a></li></ul></div></div></div></div>"
        "<div class='footer'>&#169;2026, The Authors. | Powered by Sphinx</div></body>"
    )
    keep = (
        "Needs Python 3.13.",
        "    jobs.run()",
        "The queue is a heap.",
        "Shares the state.",
        "the shared handle",
        "Since release 3 only.",
    )
    return page("jobs", body), KEPT + keep, ("Table of Contents", "Show Source", "Powered by", "next chapter")


def read_the_docs():
    # The theme as older docutils writes it: a div for each section.
    def section(title):
        return (
            "<div class='section' id='%s'><h2>%s<a class='headerlink' href='#%s'"
            " title='Permalink to this headline'>¶</a></h2>%s</div>"
            % (slug(title), title, slug(title), prose(title))
        )

    body = (
        "<body class='wy-body-for-nav'><div class='wy-grid-for-nav'>"
        "<nav data-toggle='wy-nav-shift' class='wy-nav-side'><div class='wy-side-scroll'>"
        "<div class='wy-side-nav-search'><a href='index.html' class='icon icon-home'>jobs</a></div>"
        "<div class='wy-menu wy-menu-vertical'><ul><li class='toctree-l1'><a href='a.html'>Install"
        " guide</a></li>"
        "</ul></div></div></nav><section data-toggle='wy-nav-shift' class='wy-nav-content-wrap'>"
        "<nav class='wy-nav-top' aria-label='Mobile navigation menu'><a href='index.html'>jobs</a></nav>"
        "<div class='wy-nav-content'><div class='rst-content'><div role='navigation'"
        " aria-label='Page navigation'><ul class='wy-breadcrumbs'><li><a href='index.html'>Docs"
        " home</a> &raquo;"
        "</li><li class='wy-breadcrumbs-aside'><a href='_sources/x.txt'>View page source</a></li></ul>"
        "<hr/></div>"
        "<div role='main' class='document' itemscope='itemscope' itemtype='http://schema.org/Article'>"
        "<div itemprop='articleBody'><div class='section' id='guide'><h1>Guide<a class='headerlink'"
        " href='#guide'>¶</a></h1><p>"
        + TEXT * 2
        + "</p>"
        + "".join(section(t) for t in TITLES)
        + "</div></div></div>"
        "<footer><div class='rst-footer-buttons' role='navigation' aria-label='footer navigation'>"
        "<a href='b.html' class='btn btn-neutral float-right' title='Next'>Next page</a></div><hr/>"
        "<div role='contentinfo'><p>&copy; Copyright 2026.</p></div></footer></div></div></section></div>"
        "<div class='rst-versions' data-toggle='rst-versions' role='note' aria-label='Versions'>"
        "<span class='rst-current-version'>Read the Docs v: latest</span></div></body>"
    )
    lose = ("Install guide", "View page source", "Next page", "Copyright 2026", "v: latest")
    return page("Guide", body), KEPT, lose


def mkdocs_material():
    def section(title):
        return "<h2 id='%s'>%s<a class='headerlink' href='#%s' title='Permanent link'>&para;</a></h2>%s" % (
            slug(title),
            title,
            slug(title),
            prose(title),
        )

    body = (
        "<body dir='ltr'><input class='md-toggle' type='checkbox' id='__drawer'>"
        "<label class='md-overlay' for='__drawer'></label><header class='md-header'><nav"
        " class='md-header__inner'>"
        "<div class='md-header__title'>Jobs handbook</div></nav></header>"
        "<div class='md-container' data-md-component='container'><main class='md-main'"
        " data-md-component='main'>"
        "<div class='md-main__inner md-grid'><div class='md-sidebar md-sidebar--primary'"
        " data-md-component='sidebar' data-md-type='navigation'><div class='md-sidebar__scrollwrap'>"
        "<div class='md-sidebar__inner'><nav class='md-nav md-nav--primary'><ul class='md-nav__list'>"
        "<li class='md-nav__item'><a href='a/' class='md-nav__link'>Install guide</a></li></ul></nav>"
        "</div></div></div>"
        "<div class='md-sidebar md-sidebar--secondary' data-md-type='toc'><nav class='md-nav"
        " md-nav--secondary'>"
        "<label class='md-nav__title'>Table of contents</label></nav></div>"
        "<div class='md-content' data-md-component='content'><article class='md-content__inner md-typeset'>"
        "<a href='edit' title='Edit this page' class='md-content__button md-icon'></a><h1"
        " id='guide'>Guide</h1>"
        "<p>" + TEXT * 2 + "</p><div class='admonition warning'><p class='admonition-title'>Warning</p>"
        "<p>Stop the workers first.</p></div><details class='tip'><summary>Tip</summary><p>Use two"
        " queues.</p>"
        "</details><div class='tabbed-set tabbed-alternate' data-tabs='1:2'><input checked"
        " id='__tabbed_1_1'"
        " name='__tabbed_1' type='radio'><div class='tabbed-labels'><label"
        " for='__tabbed_1_1'>pip</label></div>"
        "<div class='tabbed-content'><div class='tabbed-block'><div class='highlight'><table"
        " class='highlighttable'>"
        "<tr><td class='linenos'><div class='linenodiv'><pre><span></span><span class='normal'>1</span>\n"
        "<span class='normal'>2</span></pre></div></td><td class='code'><div><pre><span></span><code>"
        "<a id='__codelineno-0-1' name='__codelineno-0-1' href='#__codelineno-0-1'></a>pip install jobs\n"
        "<a id='__codelineno-0-2' name='__codelineno-0-2' href='#__codelineno-0-2'></a>jobs"
        " init\n</code></pre>"
        "</div></td></tr></table></div></div></div></div>"
        + "".join(section(t) for t in TITLES)
        + "<aside class='md-source-file'><span class='md-source-file__fact'>June 2026</span></aside>"
        "</article></div></div></main><footer class='md-footer'><nav class='md-footer__inner'"
        " aria-label='Footer'><a href='b/' class='md-footer__link'>Next page</a></nav></footer></div>"
        "</body>"
    )
    keep = ("Stop the workers first.", "Use two queues.", "pip install jobs\njobs init\n```")
    return page("Guide", body), KEPT + keep, ("Install guide", "Table of contents", "Next page", "```\n1\n2")


def docusaurus():
    def section(title):
        return (
            "<h2 class='anchor anchorWithStickyNavbar_LWe7' id='%s'>%s<a href='#%s' class='hash-link'"
            " aria-label='Direct link'>&#8203;</a></h2>%s" % (slug(title), title, slug(title), prose(title))
        )

    def line(text):
        return (
            "<span class='token-line' style='color:#393A34'><span class='token plain'>%s</span><br></span>"
            % text
        )

    body = (
        "<body class='navigation-with-keyboard'><div id='__docusaurus'>"
        "<nav aria-label='Main' class='navbar navbar--fixed-top'><div class='navbar__inner'>"
        "<a class='navbar__brand' href='/'>Jobs</a></div></nav><div"
        " id='__docusaurus_skipToContent_fallback'>"
        "<div class='docsWrapper_hBAB'><div class='docRoot_UBD9'>"
        "<aside class='theme-doc-sidebar-container docSidebarContainer_YfHR'><nav class='menu"
        " thin-scrollbar'>"
        "<ul class='theme-doc-sidebar-menu menu__list'><li><a class='menu__link' href='/a'>Install"
        " guide</a></li></ul>"
        "</nav></aside><main class='docMainContainer_TBSr'><div class='container padding-top--md'><div"
        " class='row'>"
        "<div class='col docItemCol_VOVn'><div class='docItemContainer_Djhp'><article>"
        "<nav class='theme-doc-breadcrumbs breadcrumbsContainer_Z_bl' aria-label='Breadcrumbs'>"
        "<ul class='breadcrumbs'><li class='breadcrumbs__item'>Docs home</li></ul></nav>"
        "<div class='tocCollapsible_ETCw theme-doc-toc-mobile'><button type='button'>On this"
        " page</button></div>"
        "<div class='theme-doc-markdown markdown'><header><h1>Guide</h1></header><p>" + TEXT * 2 + "</p>"
        "<div class='theme-admonition theme-admonition-tip admonition_xJq3 alert alert--success'>"
        "<div class='admonitionHeading_Gvgb'><span class='admonitionIcon_Rf37'></span>tip</div>"
        "<div class='admonitionContent_BuS1'><p>Use two queues.</p></div></div>"
        "<div class='language-bash codeBlockContainer_Ckt0 theme-code-block'><div"
        " class='codeBlockContent_biex'>"
        "<pre tabindex='0' class='prism-code language-bash codeBlock_bY9V thin-scrollbar'>"
        "<code class='codeBlockLines_e6Vv'>"
        + line("npm install jobs")
        + line("")
        + line("  jobs init --force")
        + "</code></pre><div class='buttonGroup__atx'><button type='button' aria-label='Copy"
        " code'>Copy</button></div>"
        "</div></div>"
        + "".join(section(t) for t in TITLES)
        + "</div><footer class='theme-doc-footer docusaurus-mt-lg'><div class='col'><a href='/edit'"
        " class='theme-edit-this-page'>Edit this page</a></div></footer></article>"
        "<nav class='docusaurus-mt-lg pagination-nav' aria-label='Docs pages'><a"
        " class='pagination-nav__link'"
        " href='/b'>Next page</a></nav></div></div><div class='col col--3'>"
        "<div class='tableOfContents_bqdL thin-scrollbar theme-doc-toc-desktop'>"
        "<ul class='table-of-contents table-of-contents__left-border'>"
        + "".join(
            "<li><a class='table-of-contents__link' href='#%s'>%s</a></li>" % (slug(t), t) for t in TITLES
        )
        + "</ul></div></div></div></div></main></div></div></div><footer class='theme-layout-footer"
        " footer'>"
        "Copyright 2026</footer></div></body>"
    )
    keep = ("Use two queues.", "```\nnpm install jobs\n\n  jobs init --force\n```")
    lose = ("Install guide", "Docs home", "Edit this page", "Next page", "Copyright 2026", "[Comments](")
    return page("Guide", body), KEPT + keep, lose


def starlight():
    def section(title):
        return (
            "<div class='sl-heading-wrapper level-h2'><h2 id='%s'>%s</h2><a class='sl-anchor-link'"
            " href='#%s'>"
            "<span aria-hidden='true' class='sl-anchor-icon'></span></a></div>%s"
            % (slug(title), title, slug(title), prose(title))
        )

    def note(kind, text):
        return (
            "<aside aria-label='%s' class='starlight-aside starlight-aside--%s'>"
            "<p class='starlight-aside__title' aria-hidden='true'>%s</p>"
            "<div class='starlight-aside__content'><p>%s</p></div>"
            "</aside>" % (kind, kind.lower(), kind, text)
        )

    def line(text):
        return "<div class='ec-line'><div class='code'>%s</div></div>" % text

    body = (
        "<body><div class='page'><header class='header'><div class='title-wrapper'><a href='/'"
        " class='site-title'>Jobs</a></div></header><nav class='sidebar' aria-label='Main'>"
        "<div id='starlight__sidebar' class='sidebar-pane'><ul class='top-level'><li><a"
        " href='/a/'>Install guide</a>"
        "</li></ul></div></nav><div class='main-frame'><div class='lg:sl-flex'>"
        "<aside class='right-sidebar-container'><div class='right-sidebar'><h2>On this page</h2></div>"
        "</aside>"
        "<div class='main-pane'><main data-pagefind-body lang='en' dir='ltr'><div class='content-panel'>"
        "<div class='sl-container'><h1 id='_top'>Guide</h1></div></div><div class='content-panel'>"
        "<div class='sl-container'><div class='sl-markdown-content'><p>"
        + TEXT * 2
        + "</p>"
        + note("Caution", "Back up the database before you upgrade.")
        + note("Tip", "See <a href='/restore/'>the restore guide</a> for the way back.")
        + "<div class='expressive-code'><figure class='frame is-terminal not-content'>"
        "<figcaption class='header'><span class='title'></span></figcaption><pre data-language='bash'>"
        "<code>"
        + line("npm install jobs")
        + line("\n")
        + line("<span class='indent'>  </span><span style='--0:#82AAFF'>jobs</span><span> init</span>")
        + "</code></pre><div class='copy'><button title='Copy to clipboard'><div></div></button></div>"
        "</figure></div>"
        + "".join(section(t) for t in TITLES)
        + "</div><footer class='sl-flex'><div class='meta sl-flex'><a href='/edit'>Edit page</a></div>"
        "<div class='pagination-links'><a href='/b/' rel='next'>Next page</a></div></footer></div>"
        "</div></main>"
        "</div></div></div></div></body>"
    )
    keep = (
        "Back up the database before you upgrade.",
        "for the way back.",
        "```\nnpm install jobs\n\n  jobs init\n```",
    )
    return page("Guide", body), KEPT + keep, ("Install guide", "On this page", "Edit page", "Next page")


def github_wiki():
    def section(title):
        return (
            "<div class='markdown-heading'><h2 class='heading-element'>%s</h2><a id='user-content-%s'"
            " class='anchor'"
            " aria-label='Permalink: %s' href='#%s'></a></div>%s"
            % (title, slug(title), title, slug(title), prose(title))
        )

    body = (
        "<body class='logged-out env-production page-responsive'><div class='application-main'>"
        "<div id='repository-container-header'><nav class='js-repo-nav UnderlineNav'><ul><li>Pull"
        " requests</li></ul>"
        "</nav></div><main id='js-repo-pjax-container'><div class='clearfix container-xl'>"
        "<div id='wiki-wrapper' class='page'><div class='d-flex flex-column gh-header'>"
        "<h1 class='flex-auto min-width-0 gh-header-title'>Guide</h1></div><div id='wiki-content'"
        " class='mt-4'>"
        "<div class='Layout Layout--flowRow-until-md Layout--sidebarPosition-end'><div class='Layout-main'>"
        "<div id='wiki-body' class='gollum-markdown-content'><div class='markdown-body'><p>"
        + TEXT
        * 2
        + "</p><div class='highlight highlight-source-shell notranslate position-relative overflow-auto'>"
        "<pre>jobs init\njobs run</pre></div>"
        + "".join(section(t) for t in TITLES)
        + "</div></div></div><div class='Layout-sidebar'><div class='wiki-rightbar'><nav"
        " id='wiki-pages-box'>"
        "<h3>Pages 14</h3><ul><li><a href='/w/a'>Install guide</a></li></ul></nav><h5>Clone this wiki"
        " locally</h5>"
        "</div></div></div></div></div></div></main></div><footer class='footer' role='contentinfo'>"
        "GitHub, Inc.</footer></body>"
    )
    return (
        page("Guide", body),
        (*KEPT, "jobs init\njobs run"),
        ("Pull requests", "Install guide", "GitHub, Inc."),
    )


def javadoc():
    names = ("getAuthor", "setOptions", "share", "getNavigationMenu", "banner")

    def detail(name):
        return (
            "<li><section class='detail' id='%s(int)'><h3>%s</h3><div class='member-signature'>"
            "<span class='modifiers'>public</span>&nbsp;<span class='return-type'>void</span>&nbsp;"
            "<span class='element-name'>%s</span>(int&nbsp;n)</div><div class='block'>Describes %s to a"
            " caller."
            "</div></section></li>" % (name, name, name, name)
        )

    body = (
        "<body class='class-declaration-page'><div class='flex-box'><header role='banner'"
        " class='flex-header'>"
        "<nav role='navigation'><div class='top-nav' id='navbar-top'><ul id='navbar-top-firstrow'"
        " class='nav-list'>"
        "<li><a href='overview.html'>Overview</a></li></ul></div></nav></header><div class='flex-content'>"
        "<main role='main'><div class='header'><div class='sub-title'><span"
        " class='package-label-in-type'>Package"
        "</span>&nbsp;<a href='package-summary.html'>org.example.jobs</a></div>"
        "<h1 title='Class Queue' class='title'>Class Queue</h1></div>"
        "<section class='class-description' id='class-description'><hr><div class='type-signature'>"
        "<span class='modifiers'>public class </span><span class='element-name"
        " type-name-label'>Queue</span></div>"
        "<div class='block'>"
        + TEXT
        * 2
        + "</div><dl class='notes'><dt>Since:</dt><dd>1.8</dd></dl></section>"
        "<section class='details'><ul class='details-list'><li><section class='method-details'"
        " id='method-detail'>"
        "<h2>Method Details</h2><ul class='member-list'>"
        + "".join(map(detail, names))
        + "</ul></section></li></ul>"
        "</section></main><footer role='contentinfo'><hr><p class='legal-copy'><small>Copyright"
        " 2026</small></p>"
        "</footer></div></div></body>"
    )
    keep = tuple(x for n in names for x in ("### %s" % n, "Describes %s to a caller." % n))
    return page("Queue", body), (*keep, "Class Queue", "Since:"), ("Overview", "Copyright 2026")


def man_page():
    # mandoc's HTML, as the BSD manuals and Debian's serve it.
    titles = ("NAME", "OPTIONS", "SHARE FILES", "AUTHORS", "NAVIGATION KEYS")

    def section(title):
        return (
            "<section class='Sh'><h1 class='Sh' id='%s'><a class='permalink' href='#%s'>%s</a></h1>"
            "<p class='Pp'>%s</p><dl class='Bl-tag'><dt id='%s-f'><code class='Fl'>-f</code></dt>"
            "<dd>%s</dd></dl>"
            "</section>" % (title, title, title, said(title), title, TEXT)
        )

    body = (
        "<body><div id='header'><div id='upperheader'><h1 id='logo'><a href='/'>Manuals</a></h1></div>"
        "<div id='navbar'><p class='hidecss'><a href='#content'>Skip Quicknav</a></p></div></div>"
        "<div id='content'><div class='panels' id='panels'><div class='panel' role='complementary'>"
        "<div class='panel-heading' role='heading'>other versions</div></div></div><div"
        " class='maincontent'>"
        "<div class='mandoc'><table class='head'><tr><td class='head-ltitle'>JOBS(1)</td>"
        "<td class='head-vol'>General Commands Manual</td><td class='head-rtitle'>JOBS(1)</td></tr></table>"
        "<div class='manual-text'>" + "".join(map(section, titles)) + "</div></div></div></div>"
        "<div id='footer'><p>Page last updated 2026-06-01</p></div></body>"
    )
    keep = tuple(x for t in titles for x in (t, said(t)))
    return page("jobs(1)", body), keep, ("Skip Quicknav", "other versions", "Page last updated")


PAGES = [
    (make.__name__, *make())
    for make in (
        sphinx,
        read_the_docs,
        mkdocs_material,
        docusaurus,
        starlight,
        github_wiki,
        javadoc,
        man_page,
    )
]
