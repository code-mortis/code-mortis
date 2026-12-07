import { Sparkles } from "lucide-react";
import { Link, useLocation } from "react-router-dom";
import { useWorkspaceNavigation } from "../hooks/use-workspace-navigation";
import { getInboxReturn } from "../lib/inbox-filters";
import { getRepositoryReturn } from "../lib/navigation";
import { findingChatPath, type FindingChatMetadata } from "../lib/repository-chat-finding";
import { Button } from "./ui/button";

export function FindingChatLink(findingChat: FindingChatMetadata) {
  const location = useLocation();
  const { repository } = useWorkspaceNavigation();
  if (repository?.id === findingChat.repositoryId && repository.chat_settings?.enabled === false) return null;
  return <Button asChild size="sm" variant="ghost" className="min-h-11 whitespace-normal sm:min-h-8">
    <Link to={findingChatPath(findingChat.repositoryId, findingChat.finding)} state={{
      inbox: getInboxReturn(location.state), repository: getRepositoryReturn(location.state), findingChat,
    }} aria-label="Ask about this finding">
      <Sparkles aria-hidden="true" />Ask
    </Link>
  </Button>;
}
