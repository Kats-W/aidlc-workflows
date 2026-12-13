import remarkCjkFriendly from 'remark-cjk-friendly';
import remarkGfm from 'remark-gfm';

// Markdown extensions for assistant answers. remark-gfm renders the tables (and strikethrough,
// task lists, bare URLs) the model writes; without it a table shows as raw "| a | b |" lines.
export const remarkPlugins = [remarkGfm, remarkCjkFriendly];
