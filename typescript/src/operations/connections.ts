import {
  newHTTP,
  newSnowflakeSQL,
  type SQL,
  type HTTP,
} from "@haikeilabs/connector-contracts/kei/connection/index";
import { snowflakeJwt } from "../connectors/snowflake.js";

/** Connection configuration is metadata; credentials are released per call. */
export type ConnectionKind =
  | "http_bearer"
  | "graphql_bearer"
  | "http_header"
  | "http_basic"
  | "sql_dsn"
  | "key_pair_jwt"
  | "token_exchange";

/** The requested connection kind is not supported by the TypeScript runner. */
export class UnsupportedConnection extends Error {
  constructor() {
    super("Unsupported connection kind in TypeScript OperationRunner");
    this.name = "UnsupportedConnection";
  }
}

/** Build an HTTP connection only after authorization and credential release. */
export function buildConnection(
  kind: ConnectionKind,
  baseURL: string,
  credential: string,
  headerName?: string,
  engine?: string,
  fixedHeaders?: Record<string, string>,
): HTTP | SQL {
  if (kind === "key_pair_jwt" && engine === "snowflake") {
    try {
      const data = JSON.parse(credential) as Record<string, unknown>;
      if (
        !data ||
        typeof data !== "object" ||
        typeof data.account !== "string" ||
        !/^[a-zA-Z0-9_.-]+$/.test(data.account.trim()) ||
        typeof data.user !== "string" ||
        !data.user.trim() ||
        typeof data.private_key !== "string" ||
        !data.private_key.trim()
      )
        throw new Error();
      for (const name of ["role", "warehouse", "database"])
        if (data[name] !== undefined && typeof data[name] !== "string")
          throw new Error();
      const account = data.account.trim();
      const user = data.user,
        key = data.private_key;
      let jwt = snowflakeJwt(account, user, key, new Date(), 600_000);
      let refresh = Date.now() + 300_000;
      return newSnowflakeSQL({
        baseURL:
          baseURL || `https://${account.toLowerCase()}.snowflakecomputing.com`,
        token: async () => {
          if (Date.now() >= refresh) {
            jwt = snowflakeJwt(account, user, key, new Date(), 600_000);
            refresh = Date.now() + 300_000;
          }
          return jwt;
        },
        role: data.role as string | undefined,
        warehouse: data.warehouse as string | undefined,
        database: data.database as string | undefined,
      });
    } catch {
      throw new Error("invalid Snowflake key pair");
    }
  }
  switch (kind) {
    case "http_bearer":
    case "graphql_bearer":
      return newHTTP(baseURL, "bearer", credential, undefined, fixedHeaders);
    case "http_header":
      return newHTTP(baseURL, "header", credential, headerName, fixedHeaders);
    case "http_basic":
      return newHTTP(baseURL, "basic", credential, undefined, fixedHeaders);
    default:
      throw new UnsupportedConnection();
  }
}

/** SQL and the remaining connection kinds require a future runtime integration. */
export function assertSupportedConnection(
  kind: ConnectionKind,
  engine = "",
  transport = "http",
): void {
  if (kind === "key_pair_jwt" && engine === "snowflake" && transport === "sql")
    return;
  if (transport !== "http" && transport !== "graphql")
    throw new UnsupportedConnection();
  if (
    !["http_bearer", "graphql_bearer", "http_header", "http_basic"].includes(
      kind,
    )
  )
    throw new UnsupportedConnection();
}
