"""
The rule catalog: one auditable dict, and the only place a rule's copy lives.

Keeping `meaning` and `action` here rather than in a template is what lets the
same rule render in the report page, an API response and a management command
without duplicating copy.

A note on register, because it is load-bearing. This tool measures **whether
software can recover the facts on the page**. It does not predict whether an
application will be rejected, and no string in this file may imply that it can.
The moment a score claims to predict outcomes, every number in it becomes
indefensible.

Two codes from the source design are deliberately absent:

* ``INVALID_EMBEDDED_FONT`` needs a font parser that reports failure; pypdf does
  not have one, and a check that cannot fail is worse than no check.
* ``INVISIBLE_TEXT`` needs text render mode 3, which pdfplumber does not expose.
  ``WHITE_TEXT`` covers the common case.
* ``SPLIT_CHARACTER_SPACING`` needs the content stream's own text runs. pdfplumber
  emits one item per character by construction, so the ratio is 100% for every
  file ever written and the check cannot discriminate. A check that always fires
  is worse than no check.

They belong here the day the extraction layer can actually answer them.
"""

# Order in which categories are presented in a report.
CATEGORY_ORDER = ['parseability', 'layout', 'sections', 'contact', 'dates', 'content']

SEVERITY_ORDER = ['blocker', 'warning', 'tip']

ATS_RULE_CATALOG_V1 = {
    # ---------------------------------------------------------------- parseability
    'NO_TEXT_LAYER': {
        'severity': 'blocker', 'category': 'parseability', 'cap': 10,
        'meaning': 'The file carries no extractable text, so a parser recovers nothing from it.',
        'action': 'Export the resume as a text PDF rather than an image or a scan.',
    },
    'IMAGE_ONLY_DOCUMENT': {
        'severity': 'blocker', 'category': 'parseability', 'cap': 10,
        'meaning': 'The pages are mostly images with almost no text behind them, which is what a '
                   'scan looks like to a parser.',
        'action': 'Export from the original document rather than scanning a printout.',
    },
    'GARBLED_TEXT': {
        'severity': 'blocker', 'category': 'parseability', 'cap': 25,
        'meaning': 'The extracted text does not read as words, so the font encoding is not '
                   'mapping back to characters.',
        'action': 'Re-export the PDF from the source document, or switch to a standard font.',
    },
    'TYPE3_FONT': {
        'severity': 'blocker', 'category': 'parseability', 'cap': 25,
        'meaning': 'The file uses a Type 3 font, whose glyphs are drawings rather than characters '
                   'a parser can read back.',
        'action': 'Re-export with a TrueType or OpenType font.',
    },
    'FILE_TOO_LARGE': {
        'severity': 'blocker', 'category': 'parseability', 'cap': 40,
        'meaning': 'The file is large enough that some upload forms and parsers reject it outright.',
        'action': 'Compress or remove embedded images and re-export.',
    },
    'ENCRYPTED_PDF': {
        'severity': 'blocker', 'category': 'parseability', 'cap': 40,
        'meaning': 'The file is encrypted, so a parser cannot open it without the password.',
        'action': 'Save an unprotected copy for applications.',
    },
    'XFA_FORM': {
        'severity': 'blocker', 'category': 'parseability', 'cap': 40,
        'meaning': 'The file is an XFA form. Most readers and nearly all parsers do not support '
                   'the format.',
        'action': 'Print or export to a standard PDF.',
    },
    'PDF_PORTFOLIO': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 15,
        'meaning': 'The file is a PDF portfolio — a container holding other files rather than a '
                   'document.',
        'action': 'Send the resume itself as a plain PDF.',
    },
    'REPLACEMENT_CHARACTERS': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 15,
        'meaning': 'The text contains replacement characters, which means some glyphs did not '
                   'survive extraction.',
        'action': 'Re-export from the source document, or change the font used for those characters.',
    },
    'PRIVATE_USE_CHARACTERS': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 15,
        'meaning': 'The text uses private-use characters, which carry no standard meaning outside '
                   'the font that drew them.',
        'action': 'Replace icon fonts with real text or images with alt text.',
    },
    'LIGATURE_CHARACTERS': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 10,
        'meaning': 'Ligature characters appear in the extracted text, so words like "efficient" '
                   'may not match a keyword search.',
        'action': 'Turn off ligatures in the source document before exporting.',
    },
    'NON_EMBEDDED_FONTS': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 5,
        'meaning': 'Some fonts are referenced but not embedded, so the file renders differently '
                   'on a machine that lacks them.',
        'action': 'Embed all fonts when exporting.',
    },
    'WHITE_TEXT': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 15,
        'meaning': 'The file draws white text, which a reader cannot see but a parser still reads.',
        'action': 'Remove hidden text — recruiters and systems both treat it as an attempt to '
                  'game a filter.',
    },
    'LOW_TEXT_DENSITY': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 10,
        'meaning': 'There is very little text per page, so much of the content may be locked '
                   'inside images.',
        'action': 'Make sure the content is real text, not a picture of text.',
    },
    'HIGH_IMAGE_COVERAGE': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 10,
        'meaning': 'Images cover a large share of the page, and nothing inside them is readable '
                   'to a parser.',
        'action': 'Keep the substance of the resume in text.',
    },
    'LOST_WORD_SPACING': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 10,
        'meaning': 'Words run together in the extracted text, so phrases will not match a search.',
        'action': 'Re-export from the source document rather than converting from another format.',
    },
    'VERTICAL_TEXT': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 10,
        'meaning': 'Some text is rotated, and rotated text extracts out of sequence.',
        'action': 'Keep all text horizontal.',
    },
    'ROTATED_PAGES': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 5,
        'meaning': 'One or more pages carry a rotation, which some parsers apply and others ignore.',
        'action': 'Export the pages upright rather than rotating them after the fact.',
    },
    'ACROFORM_FIELDS': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 10,
        'meaning': 'The file contains form fields, and text typed into a field is not part of the '
                   'page content a parser reads.',
        'action': 'Flatten the form, or export a plain PDF.',
    },
    'NON_STANDARD_PAGE_SIZE': {
        'severity': 'warning', 'category': 'parseability', 'deduction': 5,
        'meaning': 'The page is not a standard size, which some upload and print paths handle badly.',
        'action': 'Export at A4 or US Letter.',
    },
    'UNTAGGED_PDF': {
        'severity': 'tip', 'category': 'parseability',
        'meaning': 'The file has no structure tags. Tags are what let assistive technology and '
                   'some parsers follow the intended reading order.',
        'action': 'Export with tagged/accessible PDF turned on if the tool offers it.',
    },
    'MISSING_DOCUMENT_LANGUAGE': {
        'severity': 'tip', 'category': 'parseability',
        'meaning': 'The file declares no language.',
        'action': 'Set the document language before exporting.',
    },
    'LARGE_FILE_SIZE': {
        'severity': 'tip', 'category': 'parseability',
        'meaning': 'The file is larger than most resumes, usually because of embedded images.',
        'action': 'Compress images if you want a smaller file; nothing here is broken.',
    },
    'DEGRADED_TEXT_EXTRACTION': {
        'severity': 'tip', 'category': 'parseability',
        'meaning': 'Two PDF readers disagreed sharply about how much text this file contains. One '
                   'could not decode its font encoding and recovered almost nothing; the other '
                   'read it fine. The words below come from the reader that succeeded, and the '
                   'layout checks could not run at all.',
        'action': 'Nothing here is necessarily wrong with the resume, but a parser that hits the '
                  'same wall would read very little of it. Re-exporting with a common font '
                  'removes the risk.',
    },
    'TRUNCATED_ANALYSIS': {
        'severity': 'tip', 'category': 'parseability',
        'meaning': 'The document is long enough that only the first pages were analysed.',
        'action': 'No action needed — this note exists so the numbers above are read in context.',
    },

    # --------------------------------------------------------------------- layout
    'MULTI_COLUMN_LAYOUT': {
        'severity': 'blocker', 'category': 'layout', 'cap': 55,
        'meaning': 'The page is laid out in columns and the text extracts out of order, '
                   'interleaving the columns.',
        'action': 'Use a single-column layout for anything a parser must read in sequence.',
    },
    'READING_ORDER_INVERSION': {
        'severity': 'blocker', 'category': 'layout', 'cap': 55,
        'meaning': 'The order the text is stored in disagrees with the order it appears on the '
                   'page, so extracted text comes out shuffled.',
        'action': 'Rebuild the layout so content flows top to bottom in one column.',
    },
    'READING_ORDER_RISK': {
        'severity': 'warning', 'category': 'layout', 'deduction': 15,
        'meaning': 'Parts of the page are stored out of visual order, so some lines may extract '
                   'in the wrong sequence.',
        'action': 'Simplify the layout around floating boxes, sidebars and text frames.',
    },
    'COLUMN_GUTTER': {
        'severity': 'warning', 'category': 'layout', 'deduction': 15,
        'meaning': 'A clear vertical channel runs down the page, which is the shape of a '
                   'two-column layout.',
        'action': 'Check that the content still reads correctly top to bottom when extracted.',
    },
    'TABLE_LIKE_LAYOUT': {
        'severity': 'warning', 'category': 'layout', 'deduction': 10,
        'meaning': 'Several lines are split into columns by wide gaps, which extract as one run-on '
                   'line.',
        'action': 'Replace table-style alignment with plain lines of text.',
    },
    'TEXT_IN_MARGIN_ZONE': {
        'severity': 'warning', 'category': 'layout', 'deduction': 10,
        'meaning': 'Contact details sit in the extreme header or footer zone, which some parsers '
                   'discard as running heads.',
        'action': 'Move contact details into the body of the first page.',
    },
    'TIGHT_LINE_SPACING': {
        'severity': 'warning', 'category': 'layout', 'deduction': 5,
        'meaning': 'Lines are set very close together, which makes line grouping unreliable.',
        'action': 'Give the body text a little more leading.',
    },
    'SMALL_BODY_TEXT': {
        'severity': 'warning', 'category': 'layout', 'deduction': 10,
        'meaning': 'The body text is smaller than most resumes, which is harder both to read and '
                   'to group into lines reliably.',
        'action': 'Set the body text at 10pt or larger.',
    },
    'MANY_DISTINCT_FONTS': {
        'severity': 'warning', 'category': 'layout', 'deduction': 5,
        'meaning': 'The document mixes many fonts, which makes headings harder to tell from body '
                   'text.',
        'action': 'Settle on two font families at most.',
    },
    'NARROW_PAGE_MARGINS': {
        'severity': 'warning', 'category': 'layout', 'deduction': 5,
        'meaning': 'Text runs very close to the page edge, where it can be clipped in print and '
                   'in some previews.',
        'action': 'Leave a margin of at least half an inch.',
    },
    'TEXT_OUTSIDE_PAGE': {
        'severity': 'warning', 'category': 'layout', 'deduction': 10,
        'meaning': 'Some text falls outside the page boundary, so it is invisible on screen but '
                   'still extracted.',
        'action': 'Pull the overflowing content back inside the page.',
    },
    'NON_STANDARD_BULLET_GLYPHS': {
        'severity': 'warning', 'category': 'layout', 'deduction': 5,
        'meaning': 'Bullets are drawn with unusual characters that may extract as noise in the '
                   'middle of a line.',
        'action': 'Use a plain bullet or a hyphen.',
    },
    'REPEATED_HEADER_FOOTER': {
        'severity': 'tip', 'category': 'layout',
        'meaning': 'The same line repeats in the header or footer of every page. Some parsers '
                   'strip these, some keep them inline.',
        'action': 'Keep anything essential — your name, your email — out of the running head.',
    },
    'DENSE_PAGE': {
        'severity': 'tip', 'category': 'layout',
        'meaning': 'The pages are very full. Nothing about that is unreadable to software; it is '
                   'a readability observation only.',
        'action': 'Consider more whitespace if a person is meant to skim it.',
    },

    # ------------------------------------------------------------------- sections
    'NO_EXPERIENCE_SECTION': {
        'severity': 'blocker', 'category': 'sections', 'cap': 60,
        'meaning': 'No experience, volunteer or project history heading was found, so a parser '
                   'has nothing to map to a work-history field.',
        'action': 'Add a clearly labelled Experience section (Volunteering or Projects also count).',
    },
    'NO_RECOGNIZED_HEADINGS': {
        'severity': 'warning', 'category': 'sections', 'deduction': 15,
        'meaning': 'No standard section headings were recognised, so the document reads as one '
                   'undifferentiated block.',
        'action': 'Use conventional headings — Experience, Education, Skills.',
    },
    'FEW_SECTION_HEADINGS': {
        'severity': 'warning', 'category': 'sections', 'deduction': 10,
        'meaning': 'Only one standard section heading was recognised.',
        'action': 'Break the resume into the sections a parser expects to find.',
    },
    'NO_EDUCATION_SECTION': {
        'severity': 'warning', 'category': 'sections', 'deduction': 10,
        'meaning': 'No education heading was found, and many systems have a field expecting one.',
        'action': 'Add an Education section, even a single line.',
    },
    'NO_SKILLS_SECTION': {
        'severity': 'warning', 'category': 'sections', 'deduction': 10,
        'meaning': 'No skills heading was found, which is where keyword matching usually looks '
                   'first.',
        'action': 'Add a Skills section listing the tools and technologies you use.',
    },
    'HEADINGS_NOT_DISTINGUISHED': {
        'severity': 'warning', 'category': 'sections', 'deduction': 10,
        'meaning': 'Section headings look the same as body text, so nothing marks where one '
                   'section ends.',
        'action': 'Make headings larger, bolder, or set them in capitals.',
    },
    'VERY_SHORT_DOCUMENT': {
        'severity': 'warning', 'category': 'sections', 'deduction': 15,
        'meaning': 'The document has very few words, so there may be little for a parser to '
                   'extract.',
        'action': 'Check the export captured the whole resume.',
    },
    'NO_BULLET_POINTS': {
        'severity': 'warning', 'category': 'sections', 'deduction': 5,
        'meaning': 'No bullet lines were found, so responsibilities and achievements run together '
                   'as prose.',
        'action': 'Break responsibilities into bullets.',
    },
    'NO_ROLE_LINES': {
        'severity': 'warning', 'category': 'sections', 'deduction': 10,
        'meaning': 'No lines look like a job title paired with an employer, which is the shape a '
                   'parser looks for to build a work-history entry.',
        'action': 'Write each role as "Title, Company" or "Company — Location" on its own line.',
    },
    'NO_SUMMARY_SECTION': {
        'severity': 'tip', 'category': 'sections',
        'meaning': 'There is no summary or profile section.',
        'action': 'A short summary gives a reader the shape of your career in one paragraph. '
                  'Optional.',
    },

    # -------------------------------------------------------------------- contact
    'NO_EMAIL': {
        'severity': 'blocker', 'category': 'contact', 'cap': 50,
        'meaning': 'No email address was found. Email is the field most systems key a candidate '
                   'record on.',
        'action': 'Put a plain email address near the top of the first page.',
    },
    'NO_PHONE': {
        'severity': 'warning', 'category': 'contact', 'deduction': 15,
        'meaning': 'No phone number was found.',
        'action': 'Add a phone number in a plain format such as +1 555 123 4567.',
    },
    'NO_NAME_LINE': {
        'severity': 'warning', 'category': 'contact', 'deduction': 15,
        'meaning': 'The top of the first page does not look like a name, which is where parsers '
                   'look for one.',
        'action': 'Start the resume with your name on its own line.',
    },
    'CONTACT_NOT_ON_FIRST_PAGE': {
        'severity': 'warning', 'category': 'contact', 'deduction': 10,
        'meaning': 'Contact details appear, but not on the first page.',
        'action': 'Move them to the top of page one.',
    },
    'EMAIL_SPLIT_ACROSS_ITEMS': {
        'severity': 'warning', 'category': 'contact', 'deduction': 15,
        'meaning': 'The email address is broken across separate pieces of text, so it may extract '
                   'with a space in the middle.',
        'action': 'Type the address as one plain run of text, without styling inside it.',
    },
    'LINK_TEXT_URL_MISMATCH': {
        'severity': 'warning', 'category': 'contact', 'deduction': 10,
        'meaning': 'A link points somewhere other than the address it displays.',
        'action': 'Make the visible text and the link destination agree.',
    },
    'MULTIPLE_EMAILS': {
        'severity': 'tip', 'category': 'contact',
        'meaning': 'More than one email address appears, and a parser has to pick one.',
        'action': 'Keep a single address if you have a preference about which one is used.',
    },
    'NO_PROFESSIONAL_LINK': {
        'severity': 'tip', 'category': 'contact',
        'meaning': 'No profile, portfolio or repository link was found.',
        'action': 'Add one if your field expects it. Optional.',
    },
    'BARE_URL_WITHOUT_PROTOCOL': {
        'severity': 'tip', 'category': 'contact',
        'meaning': 'A web address appears without http:// or https://, so it may not be recognised '
                   'as a link.',
        'action': 'Write the full address, or make it a real link.',
    },
    'PHONE_FORMAT_UNUSUAL': {
        'severity': 'tip', 'category': 'contact',
        'meaning': 'The phone number uses an unusual format, which some parsers normalise badly.',
        'action': 'Digits, spaces and an optional leading + are the safest.',
    },
    'NO_LOCATION': {
        'severity': 'tip', 'category': 'contact',
        'meaning': 'No city and province or state (e.g. "Toronto, ON") was found near the '
                   'contact details.',
        'action': 'Add your city and province or state if you are comfortable sharing it. '
                  'Optional.',
    },

    # ---------------------------------------------------------------------- dates
    'NO_DATES_FOUND': {
        'severity': 'blocker', 'category': 'dates', 'cap': 60,
        'meaning': 'No dates were found, so a parser cannot place any role in time.',
        'action': 'Give each role a date range, e.g. "Mar 2021 — Present".',
    },
    'FEW_DATES': {
        'severity': 'warning', 'category': 'dates', 'deduction': 15,
        'meaning': 'Fewer than two date ranges were parsed, so most roles have no start or end.',
        'action': 'Date every role.',
    },
    'UNPARSEABLE_DATE_RANGE': {
        'severity': 'warning', 'category': 'dates', 'deduction': 15,
        'meaning': 'Something reads as a date range but matches no recognised format.',
        'action': 'Use a plain format such as "Jan 2020 — Mar 2022".',
    },
    'REVERSED_DATE_RANGE': {
        'severity': 'warning', 'category': 'dates', 'deduction': 15,
        'meaning': 'A date range ends before it starts.',
        'action': 'Check the order of the dates in that range.',
    },
    'FUTURE_DATED_ENTRY': {
        'severity': 'warning', 'category': 'dates', 'deduction': 10,
        'meaning': 'A role starts in the future, which usually means a typo in the year.',
        'action': 'Check the start year.',
    },
    'MIXED_DATE_FORMATS': {
        'severity': 'warning', 'category': 'dates', 'deduction': 5,
        'meaning': 'Dates are written in more than one format, which makes them harder to parse '
                   'consistently.',
        'action': 'Pick one format and use it throughout.',
    },
    'NO_CURRENT_ROLE_MARKER': {
        'severity': 'tip', 'category': 'dates',
        'meaning': 'No date range ends in "Present", so nothing marks a current role.',
        'action': 'Write the current role as ending in "Present" if one applies.',
    },
    'AMBIGUOUS_NUMERIC_DATE': {
        'severity': 'tip', 'category': 'dates',
        'meaning': 'A date like 03/04/2022 means March in one country and April in another.',
        'action': 'Spell the month, e.g. "Mar 2022".',
    },

    # -------------------------------------------------------------- content (tips)
    # Every rule here is human-preference advice and stays out of every number.
    'NO_QUANTIFIED_IMPACT': {
        'severity': 'tip', 'category': 'content',
        'meaning': 'Few bullets carry a number, so the scale of the work is left to the reader to '
                   'imagine.',
        'action': 'Where you have a figure, use it — team size, percentage, volume, budget.',
    },
    'WEAK_ACTION_VERBS': {
        'severity': 'tip', 'category': 'content',
        'meaning': 'Many bullets open with a phrase rather than a concrete verb.',
        'action': 'Start bullets with what you did: built, led, reduced, shipped.',
    },
    'FIRST_PERSON_PRONOUNS': {
        'severity': 'tip', 'category': 'content',
        'meaning': 'The resume uses first-person pronouns, which most resume conventions omit.',
        'action': 'Drop "I" and "my"; the subject is understood.',
    },
    'LONG_BULLETS': {
        'severity': 'tip', 'category': 'content',
        'meaning': 'Several bullets run long enough that the point arrives late.',
        'action': 'Aim for one idea per bullet.',
    },
    'HIGH_PAGE_COUNT': {
        'severity': 'tip', 'category': 'content',
        'meaning': 'The resume runs to several pages. Length is not a defect — a long career is a '
                   'long career.',
        'action': 'Only trim if the later pages are not earning their space.',
    },
    'EMPLOYMENT_GAP': {
        'severity': 'tip', 'category': 'content',
        'meaning': 'There is a gap of a year or more between dated roles. A gap is not a problem; '
                   'an unexplained gap invites a guess.',
        'action': 'A one-line note about the period, if you want to, closes the question.',
    },
    'ALL_CAPS_RUNS': {
        'severity': 'tip', 'category': 'content',
        'meaning': 'Several lines are set entirely in capitals, which reads slower.',
        'action': 'Reserve capitals for headings.',
    },
    'REPEATED_PHRASES': {
        'severity': 'tip', 'category': 'content',
        'meaning': 'Several bullets open with the same words.',
        'action': 'Vary the opening verb so each bullet lands separately.',
    },
}


def rule(code):
    return ATS_RULE_CATALOG_V1[code]


def rule_severity(code):
    return ATS_RULE_CATALOG_V1[code]['severity']


def rule_category(code):
    return ATS_RULE_CATALOG_V1[code]['category']


def rule_cap(code):
    return ATS_RULE_CATALOG_V1[code].get('cap')


def rule_deduction(code):
    return ATS_RULE_CATALOG_V1[code].get('deduction', 0)


def sort_key(code):
    """Report order: blocker -> warning -> tip, then category order, then code."""
    entry = ATS_RULE_CATALOG_V1[code]
    return (
        SEVERITY_ORDER.index(entry['severity']),
        CATEGORY_ORDER.index(entry['category']),
        code,
    )
