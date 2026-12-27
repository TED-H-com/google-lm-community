import { useQuery, useQueryClient } from "@tanstack/react-query";
import { sourceAPI } from "./api";
import { sourceCaches } from "../../app/features";
export function useSources(nb: string) {
  return useQuery({
    queryKey: ["sources", nb],
    queryFn: ({ signal }) => sourceAPI.list(nb, signal),
    refetchInterval: (q) =>
      q.state.data?.some(
        (s) => s.status === "pending" || s.status === "processing",
      )
        ? 2000
        : false,
  });
}
export function useRefreshSources(nb: string) {
  const client = useQueryClient();
  return async () => {
    await Promise.all(
      ["sources", "source", "content", "versions", ...sourceCaches].map((key) =>
        client.invalidateQueries({ queryKey: [key, nb] }),
      ),
    );
  };
}
