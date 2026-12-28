import { createElement } from 'react';
import type { Components } from 'react-markdown';
import remarkCjkFriendly from 'remark-cjk-friendly';
import remarkGfm from 'remark-gfm';

// Markdown extensions for assistant answers. remark-gfm renders the tables (and strikethrough,
// task lists, bare URLs) the model writes; without it a table shows as raw "| a | b |" lines.
export const remarkPlugins = [remarkGfm, remarkCjkFriendly];

// The same page with or without the scheme or a trailing slash, and whatever the host's case.
const pageKey = (url: string) => {
  const rest = url.replace(/^[a-z][a-z0-9+.-]*:\/\//i, '').replace(/\/+$/, '');
  const slash = rest.indexOf('/');
  return slash < 0 ? rest.toLowerCase() : rest.slice(0, slash).toLowerCase() + rest.slice(slash);
};

/**
 * Components for one answer. A link stays a link only when it points at one of that answer's
 * sources (the pages the server searched), and then goes to the source's own https URL in a new
 * tab, so following it keeps the chat. Any other link (a URL the model made up, or one planted
 * in a crawled page, or a mailto: or relative link) is shown as plain text.
 */
export function answerComponents(sourceUrls: readonly string[]): Components {
  const allowed = new Map<string, string>();
  for (const url of sourceUrls) {
    if (/^https:\/\//i.test(url)) allowed.set(pageKey(url), url);
  }
  return {
    a: ({ node: _node, href, children }) => {
      const target = href ? allowed.get(pageKey(href)) : undefined;
      if (!target) return createElement('span', null, children);
      return createElement(
        'a',
        { href: target, target: '_blank', rel: 'noreferrer' },
        children,
      );
    },
  };
}
