import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ReactMarkdown from 'react-markdown';
import { describe, expect, it } from 'vitest';
import { answerComponents, remarkPlugins } from './markdown';

const render = (text: string) =>
  renderToStaticMarkup(createElement(ReactMarkdown, { remarkPlugins }, text));

describe('assistant answer markdown', () => {
  const SOURCE = 'https://www.jibunbank.co.jp/products/homeloan/flow/refinance/';
  const withSources = (text: string, sources: string[] = [SOURCE]) =>
    renderToStaticMarkup(
      createElement(
        ReactMarkdown,
        { remarkPlugins, components: answerComponents(sources) },
        text,
      ),
    );

  it("opens a link to one of the answer's sources in a new tab", () => {
    expect(withSources(`流れ ${SOURCE} です`)).toContain(
      `<a href="${SOURCE}" target="_blank" rel="noreferrer">`,
    );
  });

  it('sends the http form of a source to its https URL', () => {
    const html = withSources('流れ http://www.jibunbank.co.jp/products/homeloan/flow/refinance です');
    expect(html).toContain(`<a href="${SOURCE}"`);
  });

  it('matches a source whatever the case of its scheme and host', () => {
    const html = withSources(
      '流れ HTTPS://WWW.JIBUNBANK.CO.JP/products/homeloan/flow/refinance/ です',
    );
    expect(html).toContain(`<a href="${SOURCE}"`);
  });

  it.each([
    ['a different path case', 'https://www.jibunbank.co.jp/PRODUCTS/homeloan/flow/refinance/'],
    ['a source with another query', `${SOURCE}?next=https://evil.example`],
    ['userinfo in front of the host', 'https://www.jibunbank.co.jp@evil.example/'],
    ['a made-up URL', 'https://www.jibunbank.co.jp/products/homeloan/apply/'],
    ['another site', 'https://evil.example/login'],
    ['a source title over another URL', `[お借換えまでの流れ](https://evil.example/?u=${SOURCE})`],
    ['mailto', '[問い合わせ](mailto:a@example.com)'],
    ['a relative link', '[流れ](/products/homeloan/flow/refinance/)'],
    ['javascript', '[流れ](javascript:alert(1))'],
  ])('shows %s as plain text', (_label, text) => {
    const html = withSources(`こちら ${text} です`);
    expect(html).not.toContain('<a ');
  });

  it('links nothing when the answer has no sources', () => {
    expect(withSources(`流れ ${SOURCE} です`, [])).not.toContain('<a ');
  });

  it('never links a source that is not https', () => {
    const http = 'http://www.jibunbank.co.jp/x/';
    expect(withSources(`流れ ${http} です`, [http])).not.toContain('<a ');
  });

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
