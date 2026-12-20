# 13FLOW self-hosted fonts

These font files are served locally by the 13FLOW application to avoid runtime calls to
Google Fonts or any third-party font CDN.

Families:

- Bricolage Grotesque: display face used for brand and headings.
- Hanken Grotesk: body/UI face.
- Geist Mono: tabular and technical UI face.

The original TTFs are kept unmodified as fallbacks. The WOFF2 copies compress the same
font tables without subsetting or changing the glyphs or naming data. They are distributed
under the [SIL Open Font License 1.1](OFL.txt). To regenerate a copy with FontTools and its
optional Brotli support:

```sh
fonttools ttLib.woff2 compress --no-glyf-transform -o <face>.woff2 <face>.ttf
```

Public pages use `/assets/fonts/13flow-fonts-v2.css`. Both versions of the stylesheet
remain available because the font route serves files with immutable caching. Use a new
URL when changing a published stylesheet or font, and keep fonts on the same origin.
