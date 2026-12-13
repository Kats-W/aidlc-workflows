import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import { describe, expect, it } from 'vitest';
import { remarkPlugins } from './markdown';

const render = (text: string) =>
  renderToStaticMarkup(createElement(ReactMarkdown, { remarkPlugins }, text));

describe('assistant answer markdown', () => {
  it('renders a GFM table as a table, not as raw pipes', () => {
    const html = render('| 取引内容 | 手数料 |\n|---|---|\n| セブン銀行ATM | 110円/回 |');
    expect(html).toContain('<table>');
    expect(html).toContain('<th>取引内容</th>');
    expect(html).toContain('<td>110円/回</td>');
    expect(html).not.toContain('|');
  });

  it('still renders Japanese bold next to full-width punctuation', () => {
    expect(render('**無料回数の確認方法：**です')).toContain('<strong>無料回数の確認方法：</strong>');
  });
});
