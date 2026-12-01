import { Switch, useToastContext } from '@librechat/client';
import { useMemoryPreferencesQuery, useUpdateMemoryPreferencesMutation } from '~/data-provider';
import { useLocalize } from '~/hooks';
import { useAuthContext } from '~/hooks/AuthContext';

export default function MemoryToggle() {
  const localize = useLocalize();
  const { showToast } = useToastContext();
  const owner = useAuthContext().user?.id ?? '';
  const preference = useMemoryPreferencesQuery(owner);
  const mutation = useUpdateMemoryPreferencesMutation(owner, {
    onSuccess: () =>
      showToast({ message: localize('com_ui_preferences_updated'), status: 'success' }),
    onError: () => {
      showToast({ message: localize('com_ui_error_updating_preferences'), status: 'error' });
      void preference.refetch();
    },
  });

  return (
    <div className="flex items-center justify-between">
      <div>
        <div id="reference-saved-memories-label">{localize('com_ui_reference_saved_memories')}</div>
        <div id="reference-saved-memories-description" className="mt-1 text-xs text-text-secondary">
          {localize('com_ui_reference_saved_memories_description')}
        </div>
      </div>
      <Switch
        checked={preference.data?.memories === true}
        onCheckedChange={(memories) => mutation.mutate({ memories })}
        disabled={!preference.data?.available || preference.isFetching || mutation.isLoading}
        aria-labelledby="reference-saved-memories-label"
        aria-describedby="reference-saved-memories-description"
      />
    </div>
  );
}
