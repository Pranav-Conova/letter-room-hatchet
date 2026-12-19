import { Navigate, Route, Routes } from "react-router-dom";
import { Layout } from "./components/Layout";
import { ApprovalDetailPage } from "./pages/ApprovalDetailPage";
import { ApprovalsPage } from "./pages/ApprovalsPage";
import { FlowPage } from "./pages/FlowPage";
import { InboxPage } from "./pages/InboxPage";
import { LetterPage } from "./pages/LetterPage";

export function App() {
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route path="/" element={<Navigate to="/flow" replace />} />
        <Route path="/flow" element={<FlowPage />} />
        <Route path="/inbox" element={<InboxPage />} />
        <Route path="/letters/:caseRef" element={<LetterPage />} />
        <Route path="/approvals" element={<ApprovalsPage />} />
        <Route path="/approvals/:caseRef" element={<ApprovalDetailPage />} />
      </Route>
    </Routes>
  );
}
