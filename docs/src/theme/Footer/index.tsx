import React, {type ReactNode} from 'react';
import clsx from 'clsx';
import Link from '@docusaurus/Link';
import {useThemeConfig} from '@docusaurus/theme-common';
import FooterLinkItem from '@theme/Footer/LinkItem';
import Wordmark from '../../components/Wordmark';
import ServiceStatus from '../../components/ServiceStatus';

import styles from './styles.module.css';

// Columns of links under headings, with the wordmark, the service status and the copyright
// line beside them. It reads the standard multi-column footer config; a link given outside a
// column joins a final untitled column, so the config stays standard either way.
type FooterItem = Parameters<typeof FooterLinkItem>[0]['item'];
type Column = {title: string | null; items: FooterItem[]};

function columns(links: unknown[]): Column[] {
  const grouped: Column[] = [];
  const loose: FooterItem[] = [];
  for (const entry of links) {
    const column = entry as {title?: string; items?: FooterItem[]};
    if (column.items) grouped.push({title: column.title ?? null, items: column.items});
    else loose.push(entry as FooterItem);
  }
  return loose.length > 0 ? [...grouped, {title: null, items: loose}] : grouped;
}

function Footer(): ReactNode {
  const {footer} = useThemeConfig();
  if (!footer) {
    return null;
  }
  const groups = columns(footer.links ?? []);

  return (
    <footer className={clsx('footer', styles.footer)}>
      <div className={clsx('container', styles.inner)}>
        <div className={styles.brand}>
          <Link to="/" className={styles.home} aria-label="Readie home">
            <Wordmark decorative className={styles.wordmark} />
          </Link>
          <ServiceStatus />
          {footer.copyright && <p className={styles.copyright}>{footer.copyright}</p>}
        </div>
        {groups.length > 0 && (
          <nav className={styles.columns} aria-label="Footer">
            {groups.map((group, i) => (
              <div key={group.title ?? i} className={styles.column}>
                {group.title && <p className={styles.title}>{group.title}</p>}
                <ul className={styles.list}>
                  {group.items.map((item, j) => (
                    <li key={j}>
                      <FooterLinkItem item={item} />
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </nav>
        )}
      </div>
    </footer>
  );
}

export default React.memo(Footer);
