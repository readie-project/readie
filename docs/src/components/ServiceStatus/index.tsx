import type {ReactNode} from 'react';
import clsx from 'clsx';
import useServiceStatus, {type ServiceStatus as Status} from '../../hooks/useServiceStatus';

import styles from './styles.module.css';

const label: Record<Status, string> = {
  checking: 'Checking system',
  up: 'All systems operational',
  down: 'System offline',
  unknown: '',
};

/**
 * The hosted service's health as a colored dot and a label, shared by the footer and the stats
 * page. `pill` draws it in a rounded outline. Renders nothing when the build has no service.
 */
export default function ServiceStatus({pill = false, className}: {pill?: boolean; className?: string}): ReactNode {
  const status = useServiceStatus();
  if (status === 'unknown') return null;
  return (
    <span className={clsx(styles.status, pill && styles.pill, className)} role="status">
      <span className={clsx(styles.dot, styles[status])} aria-hidden="true" />
      {label[status]}
    </span>
  );
}
