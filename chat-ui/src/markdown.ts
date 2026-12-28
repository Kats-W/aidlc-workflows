import { createElement } from 'react';
import type { Components } from 'react-markdown';
import remarkCjkFriendly from 'remark-cjk-friendly';
import remarkGfm from 'remark-gfm';

// Markdown extensions for assistant answers. remark-gfm renders the tables (and strikethrough,
// task lists, bare URLs) the model writes; without it a table shows as raw "| a | b |" lines.
export const remarkPlugins = [remarkGfm, remarkCjkFriendly];

// Links in an answer open in a new tab: following one in place would leave the chat and lose it.
export const markdownComponents: Components = {
  a: ({ node: _node, ...props }) =>
    createElement('a', { ...props, target: '_blank', rel: 'noreferrer' }),
};
