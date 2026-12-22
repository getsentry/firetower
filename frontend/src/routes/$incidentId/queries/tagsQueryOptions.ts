import {queryOptions} from '@tanstack/react-query';
import {Api} from 'api';
import {z} from 'zod';

const TagsSchema = z.array(z.string());

export type TagType =
  'AFFECTED_SERVICE' | 'AFFECTED_REGION' | 'ROOT_CAUSE' | 'IMPACT_TYPE';

export function tagsQueryOptions(type: TagType, {includeArchived = false} = {}) {
  return queryOptions({
    queryKey: ['Tags', type, {includeArchived}],
    queryFn: ({signal}) =>
      Api.get({
        path: '/tags/',
        query: includeArchived ? {type, include_archived: 'true'} : {type},
        signal,
        responseSchema: TagsSchema,
      }),
  });
}
