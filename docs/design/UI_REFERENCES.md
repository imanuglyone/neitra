# UI reference notes

Research date: 2026-10-03

These references informed the Neitra interface polish. They are design guidance only; the app continues to use its supplied SVG logo and local system fonts. No external images, fonts, or components were copied into the product.

## Layout and hierarchy

- [Microsoft Fluent 2 layout](https://fluent2.microsoft.design/layout) recommends using spacing to show relationships, keeping a consistent spacing rhythm, and reflowing content for different window sizes. Neitra keeps the review queue beside the document at desktop widths, gives the finding pane a stable width, and turns the empty-state steps into a vertical guide on very wide windows.
- [Microsoft Fluent 2 typography](https://fluent2.microsoft.design/typography) emphasizes a clear type hierarchy and readable contrast. Neitra keeps larger document text, larger action targets, and muted supporting labels distinct from primary actions.

## Focus and interaction

- [Linear’s interface refresh](https://linear.app/changelog/2026-03-12-ui-refresh) describes consistent headers and view controls, a quieter navigation area, and keeping the main work area easy to scan. Neitra uses those ideas to separate the sidebar, work surface, and review pane while retaining its lavender brand palette.
- [Linear’s selection guidance](https://linear.app/docs/select-issues) shows how a focused item can be highlighted and then acted on. Neitra carries the same focus between a finding card and its highlighted document text; the active item is visibly outlined and announced with `aria-current`.
- [Raycast’s UI API](https://developers.raycast.com/api-reference/user-interface) describes list/detail layouts and actions that remain usable from the keyboard. Neitra keeps finding decisions next to each review item, preserves visible focus styles, and brings the selected finding into view.

## Motion and product identity

- [Raycast’s new interface overview](https://www.raycast.com/blog/the-new-raycast) describes making an established desktop utility feel fresh while keeping it familiar and responsive. Neitra uses short entrance and focus transitions for the empty state and selected findings, and disables motion when the operating system requests reduced motion.
- The supplied `neitra-logo.svg` and `neitra-mark.svg` remain the only brand artwork. The lavender treatment comes from the app’s existing color tokens and matching logo gradients.
