import { lazy, Suspense } from 'react';
import { useRecoilState } from 'recoil';
import { settingsTabState } from './state';

const SettingsDialog = lazy(() => import('./Dialog'));

export default function GlobalSettings() {
  const [tab, setTab] = useRecoilState(settingsTabState);

  if (tab === null) return null;

  return (
    <Suspense fallback={null}>
      <SettingsDialog
        key={tab}
        open
        initialTab={tab}
        onOpenChange={(open) => {
          if (!open) setTab(null);
        }}
      />
    </Suspense>
  );
}
