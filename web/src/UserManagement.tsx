import { useEffect, useState } from "react";
import { Check, Copy, Eye, EyeOff, KeyRound, Plus, RefreshCw, Save, Trash2, UserPlus, Users, X } from "lucide-react";

import {
  createServiceToken,
  createUser,
  deleteUser,
  listServiceTokens,
  listUsers,
  revokeServiceToken,
  updateServiceToken,
  updateUserPassword,
  updateUserPermission,
  updateUserPermissions,
  type CreatedServiceToken,
  type CurrentUser,
  type ManagedUser,
  type PermissionLevel,
  type ServiceTokenRecord,
} from "./api";

const permissionLevels: Array<{ value: PermissionLevel; label: string }> = [
  { value: "view_only", label: "View only" },
  { value: "waypoint_command", label: "Waypoint command" },
  { value: "mission_planning", label: "Mission planning" },
  { value: "man_overboard", label: "Man overboard" },
  { value: "admin", label: "Admin" },
];

const expiryPresetOptions: Array<{ value: string; label: string }> = [
  { value: "7", label: "7 days" },
  { value: "30", label: "30 days" },
  { value: "90", label: "90 days" },
  { value: "180", label: "180 days" },
  { value: "365", label: "1 year (365 days)" },
  { value: "3650", label: "10 years (3650 days)" },
  { value: "custom", label: "Custom (days)..." },
];

const permissions = [
  ["read_telemetry", "Read telemetry"],
  ["read_vehicle_status", "Read vehicle status"],
  ["send_waypoint", "Send waypoints"],
  ["send_rtb", "Return to base"],
  ["set_vehicle_mode", "Set vehicle mode"],
  ["cancel_sar", "Cancel SAR"],
  ["arm_disarm", "Arm/disarm/takeoff"],
  ["rc_override", "Direct RC override (scripts)"],
  ["create_mission", "Create missions"],
  ["upload_mission", "Upload missions"],
  ["search_grid", "Search grids"],
  ["trigger_mob", "Man overboard"],
  ["manage_sitl", "Manage connections"],
  ["manage_settings", "Manage settings"],
  ["manage_video_streams", "Manage video streams"],
  ["control_cameras", "Control PTZ cameras"],
  ["manage_users", "Manage users"],
] as const;

function permissionLevelFor(user: ManagedUser): PermissionLevel {
  const permissions = new Set(user.permissions);
  if (permissions.has("manage_users")) return "admin";
  if (permissions.has("trigger_mob")) return "man_overboard";
  if (permissions.has("upload_mission")) return "mission_planning";
  if (permissions.has("send_waypoint")) return "waypoint_command";
  return "view_only";
}

export default function UserManagement({
  currentUser,
  onClose,
}: {
  currentUser: CurrentUser;
  onClose: () => void;
}) {
  const isAdmin = currentUser.permissions.includes("manage_users");
  const [users, setUsers] = useState<ManagedUser[]>([]);
  const [serviceTokens, setServiceTokens] = useState<ServiceTokenRecord[]>([]);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [permissionLevel, setPermissionLevel] = useState<PermissionLevel>("view_only");
  const [tokenNames, setTokenNames] = useState<Record<string, string>>({});
  const [tokenExpiryPresets, setTokenExpiryPresets] = useState<Record<string, string>>({});
  const [tokenCustomDays, setTokenCustomDays] = useState<Record<string, string>>({});
  const [createdToken, setCreatedToken] = useState<CreatedServiceToken | null>(null);
  const [copiedTokenName, setCopiedTokenName] = useState<string | null>(null);
  const [revealedTokens, setRevealedTokens] = useState<Record<string, boolean>>({});
  const [editTokenExpiryPreset, setEditTokenExpiryPreset] = useState<Record<string, string>>({});
  const [editTokenCustomDays, setEditTokenCustomDays] = useState<Record<string, string>>({});
  const [updatingTokenName, setUpdatingTokenName] = useState<string | null>(null);
  const [creatingTokenForUser, setCreatingTokenForUser] = useState<string | null>(null);
  const [resetPasswords, setResetPasswords] = useState<Record<string, string>>({});
  const [customPermissions, setCustomPermissions] = useState<Record<string, string[]>>({});
  const [error, setError] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [isSaving, setIsSaving] = useState(false);

  const refreshData = async () => {
    setIsLoading(true);
    setError(null);
    try {
      const [loadedUsers, loadedTokens] = await Promise.all([
        isAdmin ? listUsers() : Promise.resolve([currentUser]),
        listServiceTokens(true),
      ]);
      setUsers(loadedUsers);
      setServiceTokens(loadedTokens);
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to load account data");
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    void refreshData();
  }, [isAdmin, currentUser.username]);

  const handleCreate = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setIsSaving(true);
    setError(null);
    try {
      await createUser(username.trim(), password, permissionLevel);
      setUsername("");
      setPassword("");
      setPermissionLevel("view_only");
      await refreshData();
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to create user");
    } finally {
      setIsSaving(false);
    }
  };

  const handleCreateTokenForUser = async (event: React.FormEvent<HTMLFormElement>, targetUsername: string) => {
    event.preventDefault();
    const name = (tokenNames[targetUsername] ?? "").trim();
    const preset = tokenExpiryPresets[targetUsername] ?? "365";
    const expiresDays = Number(preset === "custom" ? (tokenCustomDays[targetUsername] ?? "365") : preset);
    if (!Number.isInteger(expiresDays) || expiresDays < 1 || expiresDays > 3650) {
      setError("Expiry must be between 1 and 3650 days");
      return;
    }
    setCreatingTokenForUser(targetUsername);
    setError(null);
    setCopiedTokenName(null);
    try {
      const result = await createServiceToken(name, {
        username: targetUsername,
        expiresDays,
      });
      setCreatedToken(result);
      setTokenNames((curr) => ({ ...curr, [targetUsername]: "" }));
      setTokenExpiryPresets((curr) => ({ ...curr, [targetUsername]: "365" }));
      setTokenCustomDays((curr) => ({ ...curr, [targetUsername]: "365" }));
      await refreshData();
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to create API token");
    } finally {
      setCreatingTokenForUser(null);
    }
  };

  const handleCopyTokenValue = async (keyId: string, tokenValue?: string) => {
    if (!tokenValue) return;
    try {
      await navigator.clipboard.writeText(tokenValue);
      setCopiedTokenName(keyId);
    } catch {
      setError("Unable to copy token to clipboard");
    }
  };

  const handleUpdateTokenExpiry = async (tokenRecord: ServiceTokenRecord) => {
    const preset = editTokenExpiryPreset[tokenRecord.name] ?? "365";
    const expiresDays = Number(preset === "custom" ? (editTokenCustomDays[tokenRecord.name] ?? "365") : preset);
    if (!Number.isInteger(expiresDays) || expiresDays < 1 || expiresDays > 3650) {
      setError("Expiry must be between 1 and 3650 days");
      return;
    }
    setUpdatingTokenName(tokenRecord.name);
    setError(null);
    try {
      await updateServiceToken(tokenRecord.name, expiresDays);
      await refreshData();
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to update API token expiration");
    } finally {
      setUpdatingTokenName(null);
    }
  };

  const handleRevokeToken = async (nameToRevoke: string) => {
    if (!confirm(`Revoke API token '${nameToRevoke}'?`)) return;
    setError(null);
    try {
      await revokeServiceToken(nameToRevoke);
      await refreshData();
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to revoke API token");
    }
  };

  const handleRoleChange = async (user: ManagedUser, value: PermissionLevel) => {
    setError(null);
    try {
      await updateUserPermission(user.username, value);
      await refreshData();
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to update permissions");
    }
  };

  const togglePermission = (usernameToUpdate: string, permission: string, enabled: boolean) => {
    setCustomPermissions((current) => {
      const selected = new Set(current[usernameToUpdate] ?? users.find((user) => user.username === usernameToUpdate)?.permissions ?? []);
      if (enabled) selected.add(permission);
      else selected.delete(permission);
      return { ...current, [usernameToUpdate]: [...selected] };
    });
  };

  const saveCustomPermissions = async (user: ManagedUser) => {
    const selected = customPermissions[user.username] ?? user.permissions;
    setError(null);
    try {
      await updateUserPermissions(user.username, selected);
      setCustomPermissions((current) => {
        const next = { ...current };
        delete next[user.username];
        return next;
      });
      await refreshData();
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to update permissions");
    }
  };

  const handlePasswordReset = async (usernameToReset: string) => {
    const newPassword = resetPasswords[usernameToReset]?.trim();
    if (!newPassword) return;
    setError(null);
    try {
      await updateUserPassword(usernameToReset, newPassword);
      setResetPasswords((current) => ({ ...current, [usernameToReset]: "" }));
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to reset password");
    }
  };

  const handleDelete = async (usernameToDelete: string) => {
    if (!confirm(`Delete user '${usernameToDelete}'?`)) return;
    setError(null);
    try {
      await deleteUser(usernameToDelete);
      await refreshData();
    } catch (caughtError) {
      setError(caughtError instanceof Error ? caughtError.message : "Unable to delete user");
    }
  };

  const activeTokens = serviceTokens.filter((token) => !token.revoked);
  const displayedUsers = isAdmin ? users.filter((u) => !u.username.startsWith("svc-")) : [currentUser];

  return (
    <section className="user-management-panel" aria-label={isAdmin ? "User management" : "Account & API keys"}>
      <div className="panel-title">
        <Users size={17} />
        <strong>{isAdmin ? "User Management" : `Account (${currentUser.username})`}</strong>
        <button className="icon-button panel-close" title="Close user management" onClick={onClose}>
          <X size={16} />
        </button>
      </div>

      {error && <p className="user-management-error">{error}</p>}

      {isAdmin && (
        <form className="user-create-form" onSubmit={handleCreate}>
          <input aria-label="New username" placeholder="Username" value={username} onChange={(event) => setUsername(event.target.value)} required />
          <input aria-label="New user password" placeholder="Password" type="password" value={password} onChange={(event) => setPassword(event.target.value)} required />
          <select aria-label="New user permission level" value={permissionLevel} onChange={(event) => setPermissionLevel(event.target.value as PermissionLevel)}>
            {permissionLevels.map((level) => <option key={level.value} value={level.value}>{level.label}</option>)}
          </select>
          <button className="user-command-button" type="submit" disabled={isSaving} title="Create user">
            <UserPlus size={16} /> Create user
          </button>
        </form>
      )}

      <div className="user-management-list-header">
        <strong>{isAdmin ? "Accounts" : "My Account"}</strong>
        <button className="icon-button" title="Refresh accounts" onClick={() => void refreshData()} disabled={isLoading}>
          <RefreshCw size={16} />
        </button>
      </div>

      {isLoading ? (
        <p className="user-management-empty">Loading accounts...</p>
      ) : displayedUsers.length === 0 ? (
        <p className="user-management-empty">No accounts found.</p>
      ) : (
        <div className="user-management-list">
          {displayedUsers.map((user) => {
            const userTokens = activeTokens.filter((token) => token.username === user.username);
            const createPreset = tokenExpiryPresets[user.username] ?? "365";
            return (
              <div className={isAdmin ? "user-management-row" : "user-management-row single-user-row"} key={user.username}>
                <strong>{user.username}</strong>
                {isAdmin ? (
                  <select aria-label={`${user.username} permission level`} value={permissionLevelFor(user)} onChange={(event) => void handleRoleChange(user, event.target.value as PermissionLevel)}>
                    {permissionLevels.map((level) => <option key={level.value} value={level.value}>{level.label}</option>)}
                  </select>
                ) : (
                  <span className="token-meta">Role: {permissionLevelFor(user).replace("_", " ")}</span>
                )}
                <div className="user-password-reset">
                  <input
                    aria-label={`New password for ${user.username}`}
                    placeholder="New password"
                    type="password"
                    value={resetPasswords[user.username] ?? ""}
                    onChange={(event) => setResetPasswords((current) => ({ ...current, [user.username]: event.target.value }))}
                  />
                  <button className="icon-button" title={`Reset ${user.username}'s password`} onClick={() => void handlePasswordReset(user.username)} disabled={!resetPasswords[user.username]?.trim()}>
                    <KeyRound size={15} />
                  </button>
                </div>
                {isAdmin && (
                  <button className="icon-button danger" title={`Delete ${user.username}`} onClick={() => void handleDelete(user.username)}>
                    <Trash2 size={15} />
                  </button>
                )}

                {isAdmin && (
                  <details className="user-permission-details">
                    <summary>Custom permissions</summary>
                    <div className="user-permission-list">
                      {permissions.map(([permission, label]) => {
                        const selected = customPermissions[user.username] ?? user.permissions;
                        return (
                          <label key={permission}>
                            <input
                              type="checkbox"
                              checked={selected.includes(permission)}
                              onChange={(event) => togglePermission(user.username, permission, event.target.checked)}
                            />
                            {label}
                          </label>
                        );
                      })}
                    </div>
                    <button className="user-command-button" onClick={() => void saveCustomPermissions(user)}>
                      <Save size={15} /> Save permissions
                    </button>
                  </details>
                )}

                <details className="user-permission-details user-tokens-drawer" open={!isAdmin}>
                  <summary>API Keys ({userTokens.length})</summary>
                  <div className="user-tokens-drawer-body">
                    <form className="user-token-inline-form" onSubmit={(event) => void handleCreateTokenForUser(event, user.username)}>
                      <input
                        aria-label={`New token name for ${user.username}`}
                        placeholder="Key name (e.g. my-script)"
                        pattern="[A-Za-z0-9_\-]{1,40}"
                        title="1-40 characters: letters, digits, '_' or '-'"
                        value={tokenNames[user.username] ?? ""}
                        onChange={(event) => setTokenNames((curr) => ({ ...curr, [user.username]: event.target.value }))}
                        required
                      />
                      <div className="token-expiry-inputs">
                        <select
                          aria-label={`New token expiry preset for ${user.username}`}
                          value={createPreset}
                          onChange={(event) => setTokenExpiryPresets((curr) => ({ ...curr, [user.username]: event.target.value }))}
                        >
                          {expiryPresetOptions.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
                        </select>
                        {createPreset === "custom" && (
                          <input
                            aria-label={`Custom expiry days for ${user.username}`}
                            type="number"
                            min={1}
                            max={3650}
                            placeholder="Days (1-3650)"
                            value={tokenCustomDays[user.username] ?? "365"}
                            onChange={(event) => setTokenCustomDays((curr) => ({ ...curr, [user.username]: event.target.value }))}
                            required
                          />
                        )}
                      </div>
                      <button
                        className="user-command-button"
                        type="submit"
                        disabled={creatingTokenForUser === user.username}
                        title={`Create API key for ${user.username}`}
                      >
                        <Plus size={15} /> Add key
                      </button>
                    </form>

                    {createdToken && createdToken.username === user.username && (
                      <div className="created-token-banner" role="status">
                        <div className="created-token-banner-header">
                          <strong>New API key created for {createdToken.username}:</strong>
                          <button className="icon-button" title="Dismiss banner" onClick={() => setCreatedToken(null)}>
                            <X size={14} />
                          </button>
                        </div>
                        <div className="created-token-value-row">
                          <input aria-label="Created API token value" readOnly value={createdToken.token} onFocus={(event) => event.target.select()} />
                          <button className="user-command-button" type="button" onClick={() => void handleCopyTokenValue("__banner__", createdToken.token)}>
                            {copiedTokenName === "__banner__" ? <><Check size={15} /> Copied</> : <><Copy size={15} /> Copy</>}
                          </button>
                        </div>
                      </div>
                    )}

                    {userTokens.length === 0 ? (
                      <p className="user-management-empty">No active API keys for {user.username}.</p>
                    ) : (
                      <div className="user-management-list">
                        {userTokens.map((token) => {
                          const isRevealed = Boolean(revealedTokens[token.name]);
                          const editPreset = editTokenExpiryPreset[token.name] ?? "365";
                          return (
                            <div className="token-management-card" key={token.name}>
                              <div className="token-management-row">
                                <strong>{token.name}</strong>
                                <span className="token-meta">
                                  Expires: {token.expires_at ? new Date(token.expires_at).toLocaleDateString() : "N/A"}
                                </span>
                                <button
                                  className="icon-button danger"
                                  title={`Delete key ${token.name}`}
                                  onClick={() => void handleRevokeToken(token.name)}
                                >
                                  <Trash2 size={15} />
                                </button>
                              </div>

                              {token.token && (
                                <div className="created-token-value-row">
                                  <input
                                    aria-label={`API key value for ${token.name}`}
                                    type={isRevealed ? "text" : "password"}
                                    readOnly
                                    value={token.token}
                                    onFocus={(event) => event.target.select()}
                                  />
                                  <button
                                    className="icon-button"
                                    type="button"
                                    title={isRevealed ? "Hide key" : "Show key"}
                                    onClick={() => setRevealedTokens((curr) => ({ ...curr, [token.name]: !isRevealed }))}
                                  >
                                    {isRevealed ? <EyeOff size={15} /> : <Eye size={15} />}
                                  </button>
                                  <button
                                    className="user-command-button"
                                    type="button"
                                    onClick={() => void handleCopyTokenValue(token.name, token.token)}
                                  >
                                    {copiedTokenName === token.name ? <><Check size={15} /> Copied</> : <><Copy size={15} /> Copy</>}
                                  </button>
                                </div>
                              )}

                              <div className="token-edit-expiry-row">
                                <span className="token-meta">Change expiration (from today):</span>
                                <select
                                  aria-label={`Expiry preset for ${token.name}`}
                                  value={editPreset}
                                  onChange={(event) =>
                                    setEditTokenExpiryPreset((curr) => ({ ...curr, [token.name]: event.target.value }))
                                  }
                                >
                                  {expiryPresetOptions.map((option) => (
                                    <option key={option.value} value={option.value}>{option.label}</option>
                                  ))}
                                </select>
                                {editPreset === "custom" && (
                                  <input
                                    aria-label={`Custom expiry days for ${token.name}`}
                                    type="number"
                                    min={1}
                                    max={3650}
                                    placeholder="Days (1-3650)"
                                    value={editTokenCustomDays[token.name] ?? "365"}
                                    onChange={(event) =>
                                      setEditTokenCustomDays((curr) => ({ ...curr, [token.name]: event.target.value }))
                                    }
                                  />
                                )}
                                <button
                                  className="user-command-button"
                                  type="button"
                                  disabled={updatingTokenName === token.name}
                                  onClick={() => void handleUpdateTokenExpiry(token)}
                                >
                                  <Save size={15} /> Update expiry
                                </button>
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                </details>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
