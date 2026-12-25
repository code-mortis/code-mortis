import { Navigate, useParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { accessLost, useApi, type Schema } from "../api";
import { ErrorNotice, Loading } from "./common";
import { ReviewRulesEditor } from "./repository-review-rules";
import { Button } from "./ui/button";

export function OrganizationReviewRules({ admin }: { admin: boolean }) {
  const { owner = "" } = useParams();
  const endpoint = `/organizations/${encodeURIComponent(owner)}/review-rules`;
  const cache = useQueryClient();
  const saved = useApi<Schema["OrganizationReviewRules"]>(endpoint, false, admin);
  if (!admin) return <Navigate to={`/organizations/${encodeURIComponent(owner)}/repositories`} replace />;
  if (saved.isPending) return <Loading />;
  const failure = saved.error && <div className="mb-4 space-y-3"><ErrorNotice error={saved.error} />
    <Button variant="outline" onClick={() => saved.refetch()}>Retry organization rules</Button></div>;
  if (!saved.data || accessLost(saved.error)) return failure;
  return <>{failure}<ReviewRulesEditor key={owner.toLowerCase()} scope="organization" endpoint={endpoint} rules={saved.data.rules}
    onSaved={async (rules) => {
      cache.setQueryData<Schema["OrganizationReviewRules"]>([endpoint], (current) => current && { ...current, rules });
      // Repository pages show how many organization rules apply.
      await cache.invalidateQueries({ queryKey: ["/repositories"], exact: true });
    }} /></>;
}
