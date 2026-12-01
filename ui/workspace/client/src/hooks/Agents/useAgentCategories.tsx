import { useMemo } from 'react';

import useLocalize from '~/hooks/useLocalize';
import { PermissionBits } from 'librechat-data-provider';
import { useListAgentsQuery } from '~/data-provider';
import { EMPTY_AGENT_CATEGORY } from '~/constants/agentCategories';

// This interface matches the structure used by the ControlCombobox component
export interface ProcessedAgentCategory {
  label: string; // Translated label
  value: string; // Category value
  className?: string;
  icon?: string;
}

/**
 * Custom hook that provides processed and translated agent categories from API
 *
 * @returns Object containing categories, emptyCategory, and loading state
 */
const useAgentCategories = () => {
  const localize = useLocalize();

  // Native agents are owner-scoped; categories come from the accessible records,
  // not from the unsupported public marketplace catalog.
  const categoriesQuery = useListAgentsQuery({ requiredPermission: PermissionBits.VIEW });
  const categories = useMemo((): ProcessedAgentCategory[] => {
    const names = new Set(['general']);
    for (const agent of categoriesQuery.data?.data ?? []) {
      if (agent.category && !['all', 'promoted'].includes(agent.category))
        names.add(agent.category);
    }
    return [...names].map((value) => ({
      label: value === 'general' ? localize(EMPTY_AGENT_CATEGORY.label) : value,
      value,
      className: 'w-full',
    }));
  }, [categoriesQuery.data, localize]);

  const emptyCategory = useMemo(
    (): ProcessedAgentCategory => ({
      label: localize(EMPTY_AGENT_CATEGORY.label),
      value: EMPTY_AGENT_CATEGORY.value,
      className: 'w-full',
    }),
    [localize],
  );

  return {
    categories,
    emptyCategory,
    isLoading: categoriesQuery.isLoading,
    error: categoriesQuery.error,
  };
};

export default useAgentCategories;
