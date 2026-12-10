import {mutationOptions, type QueryClient} from '@tanstack/react-query';
import {Api} from 'api';
import {z} from 'zod';

const CreateStatusChannelResponseSchema = z.object({id: z.string()});

export function createStatusChannelMutationOptions(queryClient: QueryClient) {
  return mutationOptions({
    mutationFn: async (incidentId: string) => {
      return Api.patch({
        path: `/incidents/${incidentId}/`,
        body: {create_status_channel: true},
        responseSchema: CreateStatusChannelResponseSchema,
      });
    },
    onSettled: (_data, _error, incidentId) => {
      queryClient.invalidateQueries({queryKey: ['IncidentDetail', incidentId]});
    },
  });
}
