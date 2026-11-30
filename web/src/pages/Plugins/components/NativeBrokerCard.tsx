import { AlertTriangle } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { OrderModeBadge } from '@/components/orders/OrderModeBadge';
import { BrandMark } from '@/pages/ChatAgent/components/mcp/BrandMark';
import type { NativeOrderBroker } from '@/pages/ChatAgent/utils/api/orders';
import { BrokerCapabilities } from './BrokerageCard';
import { RowNote } from './RowNote';
import './BrokerageCard.css';

/**
 * A broker this deployment runs itself: one account, one mode, no catalog row
 * and nothing to connect from here.
 *
 * Drawn with the shipped brokers' card rather than a strip above them, so the
 * grid holds one kind of card and the reader compares them on the same terms.
 * Its groups are in force rather than offered -- the deployment named the
 * account and its mode -- which is why every one is drawn settled, and the
 * live rung keeps the amber warning the rest of the app gives real money.
 */
export function NativeBrokerCard({ broker }: { broker: NativeOrderBroker }) {
  const { t } = useTranslation();
  const capabilities = broker.capabilities ?? [];
  const granted = capabilities.map((group) => group.key);
  const live = broker.mode === 'live';
  return (
    <article className="broker-card" data-testid={`native-broker-${broker.name}`}>
      <header className="broker-card-head">
        <span className="broker-card-mark">
          <BrandMark name={broker.label} size="lg" />
        </span>
        <div className="broker-card-id">
          <Link
            className="broker-card-open"
            to={`/orders?${new URLSearchParams({ vendor: broker.name })}`}
          >
            {broker.label}
          </Link>
          <div className="broker-card-meta">
            <span>{t('plugins:brokerages.nativeConfigured')}</span>
          </div>
        </div>
        {broker.mode && (
          <div className="broker-card-end">
            <OrderModeBadge mode={broker.mode} />
          </div>
        )}
      </header>

      {capabilities.length > 0 && (
        <BrokerCapabilities name={broker.name} capabilities={capabilities} granted={granted} />
      )}

      {live && (
        <footer className="broker-card-foot">
          <div className="broker-card-notes">
            <RowNote icon={AlertTriangle} tone="warning">
              {t('plugins:brokerages.nativeLiveApproval')}
            </RowNote>
          </div>
        </footer>
      )}
    </article>
  );
}
