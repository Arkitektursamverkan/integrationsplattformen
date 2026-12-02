import { useState } from "react";
import {
  Alert, Box, Button, Card, CardContent, Chip, MenuItem, Table, TableBody, TableCell, TableHead,
  TableRow, TextField, Typography,
} from "@mui/material";
import { useSnackbar } from "notistack";
import { useUpdateFlow, type Flow } from "@/api/flows";
import type { ExecutionLog } from "@/api/executions";
import type { Connection } from "@/api/connections";

/** The flow's write block (backend: services/aterskrivning.py). */
interface WriteBlock {
  connection_id: string;
  mode?: "preview" | "write";
  key_field?: string;
  fields: { from: string | string[]; to: string; values?: Record<string, string> }[];
}

interface RowRef { key: string; label: string | null; error?: string }
interface Change { key: string; label: string | null; fields: Record<string, { from: unknown; to: unknown }> }

/** What a run reports about its write-back (execution.details.write). */
interface WriteOutcome {
  mode: "preview" | "write";
  target: string;
  rows: number;
  updated: number;
  unchanged: number;
  without_key: number;
  created_count?: number;
  linked_count?: number;
  missing_count: number;
  missing: RowRef[];
  failed_count: number;
  failed: RowRef[];
  changes: Change[];
  warnings: string[];
}

const SHOWN_CHANGES = 25;

const shown = (v: unknown) => (v === "" || v === null || v === undefined ? "—" : String(v));

/**
 * The write-back of a flow: where its records are written, in which mode, and
 * what the latest run changed (or, in preview, would change). The block itself
 * is set through the API; here an administrator reads it and switches between
 * preview and write.
 */
export default function WriteBack({ flow, connections, executions }: {
  flow: Flow;
  connections: Connection[] | undefined;
  executions: ExecutionLog[] | undefined;
}) {
  const { enqueueSnackbar } = useSnackbar();
  const updateFlow = useUpdateFlow();
  const block = (flow.flow_definition as { write?: WriteBlock } | null)?.write;
  const [mode, setMode] = useState<"preview" | "write">(block?.mode ?? "preview");
  const [showAll, setShowAll] = useState(false);
  if (!block) return null;

  const target = connections?.find((c) => c.id === block.connection_id);
  const latest = executions?.find((e) => (e.details as { write?: WriteOutcome } | null)?.write);
  const outcome = (latest?.details as { write?: WriteOutcome } | null)?.write;
  const savedMode = block.mode ?? "preview";

  const save = async () => {
    try {
      await updateFlow.mutateAsync({
        flow_id: flow.id,
        flow_definition: { ...(flow.flow_definition ?? {}), write: { ...block, mode } },
      });
      enqueueSnackbar(mode === "write" ? "The flow now writes to the target" : "The flow now only previews", { variant: "success" });
    } catch {
      enqueueSnackbar("Failed to save", { variant: "error" });
    }
  };

  const changes = outcome?.changes ?? [];
  const visible = showAll ? changes : changes.slice(0, SHOWN_CHANGES);

  return (
    <Card sx={{ mb: 2 }}>
      <CardContent>
        <Typography variant="body2" sx={{ color: "text.secondary", mb: 2 }}>
          After each run the records are written to columns on rows that already exist in the target.
          Rows are never created or deleted, and only values that differ are written.
        </Typography>

        <Box sx={{ display: "flex", gap: 2, alignItems: "center", flexWrap: "wrap", mb: 2 }}>
          <Typography variant="body2">
            Target: <strong>{target ? `${target.name} (${target.connector_type})` : block.connection_id}</strong>
          </Typography>
          <TextField
            select size="small" label="Mode" value={mode} sx={{ minWidth: 260 }}
            onChange={(e) => setMode(e.target.value as "preview" | "write")}
          >
            <MenuItem value="preview">Preview – write nothing, report changes</MenuItem>
            <MenuItem value="write">Write to the target</MenuItem>
          </TextField>
          <Button variant="contained" size="small" disabled={mode === savedMode || updateFlow.isPending} onClick={save}>
            Save
          </Button>
          <Chip
            size="small" color={savedMode === "write" ? "warning" : "default"}
            label={savedMode === "write" ? "Writes on every run" : "Preview only"}
          />
        </Box>

        <Table size="small" sx={{ mb: 2 }}>
          <TableHead>
            <TableRow><TableCell>Record field</TableCell><TableCell>Target column</TableCell></TableRow>
          </TableHead>
          <TableBody>
            {block.fields.map((f) => (
              <TableRow key={f.to}>
                <TableCell>{Array.isArray(f.from) ? f.from.join(" + ") : f.from}</TableCell>
                <TableCell>{f.to}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>

        {!outcome && (
          <Typography variant="body2" sx={{ color: "text.secondary" }}>
            No run has reported a write-back yet. Click "Execute Now".
          </Typography>
        )}
        {outcome && latest && (
          <>
            <Typography variant="subtitle2" gutterBottom>
              Latest run ({new Date(latest.started_at).toLocaleString()}) –{" "}
              {outcome.mode === "write" ? "written" : "preview, nothing written"}
            </Typography>
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", mb: 1 }}>
              <Chip size="small" color="primary" label={`${outcome.updated} rows ${outcome.mode === "write" ? "updated" : "would change"}`} />
              {(outcome.created_count ?? 0) > 0 && (
                <Chip size="small" color="primary" label={`${outcome.created_count} rows ${outcome.mode === "write" ? "created" : "would be created"}`} />
              )}
              {(outcome.linked_count ?? 0) > 0 && (
                <Chip size="small" label={`${outcome.linked_count} tied to an existing row`} />
              )}
              <Chip size="small" label={`${outcome.unchanged} unchanged`} />
              {outcome.missing_count > 0 && <Chip size="small" color="warning" label={`${outcome.missing_count} rows not found in the target`} />}
              {outcome.without_key > 0 && <Chip size="small" label={`${outcome.without_key} records without a row id`} />}
              {outcome.failed_count > 0 && <Chip size="small" color="error" label={`${outcome.failed_count} failed`} />}
            </Box>
            {outcome.warnings.map((w) => <Alert key={w} severity="warning" sx={{ mb: 1 }}>{w}</Alert>)}
            {outcome.failed.map((f) => (
              <Alert key={f.key} severity="error" sx={{ mb: 1 }}>{f.label ?? f.key}: {f.error}</Alert>
            ))}
            {outcome.missing.length > 0 && (
              <Typography variant="body2" sx={{ color: "text.secondary", mb: 1 }}>
                Not found in the target: {outcome.missing.map((m) => m.label ?? m.key).join(", ")}
              </Typography>
            )}
            {changes.length > 0 && (
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>Row</TableCell><TableCell>Column</TableCell><TableCell>From</TableCell><TableCell>To</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {visible.flatMap((c) => Object.entries(c.fields).map(([column, v]) => (
                    <TableRow key={`${c.key}-${column}`}>
                      <TableCell>{c.label ?? c.key}</TableCell>
                      <TableCell>{column}</TableCell>
                      <TableCell sx={{ whiteSpace: "pre-line", color: "text.secondary" }}>{shown(v.from)}</TableCell>
                      <TableCell sx={{ whiteSpace: "pre-line" }}>{shown(v.to)}</TableCell>
                    </TableRow>
                  )))}
                </TableBody>
              </Table>
            )}
            {changes.length > SHOWN_CHANGES && (
              <Button size="small" sx={{ mt: 1 }} onClick={() => setShowAll(!showAll)}>
                {showAll ? "Show fewer" : `Show all ${changes.length} listed rows`}
              </Button>
            )}
            {outcome.updated > changes.length && (
              <Typography variant="caption" sx={{ display: "block", mt: 1, color: "text.secondary" }}>
                The run lists the first {changes.length} of {outcome.updated} changed rows.
              </Typography>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
