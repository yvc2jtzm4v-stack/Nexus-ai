
import React, { useCallback, useEffect, useState } from "react";
import {
  ActivityIndicator,
  FlatList,
  RefreshControl,
  StatusBar,
  StyleSheet,
  Text,
  View,
} from "react-native";

const API_URL = "https://nexus-ai-api-rtqd.onrender.com";

type Market = {
  market: string;
  last_price: number;
  change_24h: number;
  volume_24h: number;
};

type Overview = {
  market_count: number;
  gainers: Market[];
  losers: Market[];
};

type Signal = {
  market: string;
  price: number;
  change_24h_percent: number;
  volume_24h: number;
  score: number;
  signal: "WATCH_LONG" | "WATCH_SHORT" | "NEUTRAL";
  reason: string;
};

type SignalsResponse = {
  market_count_scanned: number;
  watch_long: Signal[];
  watch_short: Signal[];
  neutral_count: number;
};

function formatPrice(value: number) {
  return Number(value).toLocaleString("en-IN", {
    maximumFractionDigits: 6,
  });
}

function formatVolume(value: number) {
  return Number(value).toLocaleString("en-IN", {
    notation: "compact",
    maximumFractionDigits: 2,
  });
}

function MarketRow({
  item,
  positive,
}: {
  item: Market;
  positive: boolean;
}) {
  const change = Number(item.change_24h) || 0;

  return (
    <View style={styles.marketRow}>
      <View style={styles.marketInfo}>
        <Text style={styles.marketName}>{item.market}</Text>
        <Text style={styles.marketPrice}>
          ₹ {formatPrice(Number(item.last_price) || 0)}
        </Text>
        <Text style={styles.volume}>
          Volume: {formatVolume(Number(item.volume_24h) || 0)}
        </Text>
      </View>

      <View
        style={[
          styles.changeBadge,
          {
            backgroundColor: positive
              ? "rgba(35,205,145,0.12)"
              : "rgba(255,91,112,0.12)",
          },
        ]}
      >
        <Text
          style={[
            styles.changeText,
            { color: positive ? "#35D6A0" : "#FF7185" },
          ]}
        >
          {change >= 0 ? "+" : ""}
          {change.toFixed(2)}%
        </Text>
      </View>
    </View>
  );
}

function SignalRow({ item }: { item: Signal }) {
  const isLong = item.signal === "WATCH_LONG";
  const isShort = item.signal === "WATCH_SHORT";
  const signalColor = isLong
    ? "#35D6A0"
    : isShort
      ? "#FF7185"
      : "#A9BCFF";

  return (
    <View style={styles.signalCard}>
      <View style={styles.signalTop}>
        <View style={styles.signalInfo}>
          <Text style={styles.marketName}>{item.market}</Text>
          <Text style={styles.marketPrice}>
            ₹ {formatPrice(item.price)}
          </Text>
        </View>

        <View
          style={[
            styles.signalBadge,
            { borderColor: signalColor },
          ]}
        >
          <Text style={[styles.signalBadgeText, { color: signalColor }]}>
            {item.signal.replace("_", " ")}
          </Text>
        </View>
      </View>

      <View style={styles.signalStats}>
        <View>
          <Text style={styles.miniLabel}>SIGNAL SCORE</Text>
          <Text style={[styles.scoreValue, { color: signalColor }]}>
            {Number(item.score).toFixed(1)}/100
          </Text>
        </View>

        <View>
          <Text style={styles.miniLabel}>24H CHANGE</Text>
          <Text
            style={[
              styles.scoreValue,
              {
                color:
                  item.change_24h_percent >= 0
                    ? "#35D6A0"
                    : "#FF7185",
              },
            ]}
          >
            {item.change_24h_percent >= 0 ? "+" : ""}
            {Number(item.change_24h_percent).toFixed(2)}%
          </Text>
        </View>

        <View>
          <Text style={styles.miniLabel}>24H VOLUME</Text>
          <Text style={styles.volumeValue}>
            {formatVolume(item.volume_24h)}
          </Text>
        </View>
      </View>

      <Text style={styles.signalReason}>{item.reason}</Text>
    </View>
  );
}

export default function HomeScreen() {
  const [data, setData] = useState<Overview | null>(null);
  const [signals, setSignals] = useState<SignalsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [signalError, setSignalError] = useState("");

  const loadDashboard = useCallback(async () => {
    try {
      setError("");
      setSignalError("");

      const overviewResponse = await fetch(
        `${API_URL}/api/v1/overview?limit=8`
      );

      if (!overviewResponse.ok) {
        throw new Error(`Server error: ${overviewResponse.status}`);
      }

      const overviewResult: Overview = await overviewResponse.json();
      setData(overviewResult);
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "Unable to connect to Nexus AI API"
      );
    }

    try {
      const signalResponse = await fetch(
        `${API_URL}/api/v1/signals?limit=10`
      );

      if (!signalResponse.ok) {
        throw new Error(`Signal API error: ${signalResponse.status}`);
      }

      const signalResult: SignalsResponse = await signalResponse.json();
      setSignals(signalResult);
    } catch (err) {
      setSignalError(
        err instanceof Error
          ? err.message
          : "Unable to load market signals"
      );
    }

    setLoading(false);
    setRefreshing(false);
  }, []);

  useEffect(() => {
    loadDashboard();
  }, [loadDashboard]);

  const onRefresh = () => {
    setRefreshing(true);
    loadDashboard();
  };

  return (
    <View style={styles.screen}>
      <StatusBar barStyle="light-content" backgroundColor="#080D18" />

      <FlatList
        data={data?.gainers || []}
        keyExtractor={(item, index) => item.market || String(index)}
        refreshControl={
          <RefreshControl
            refreshing={refreshing}
            onRefresh={onRefresh}
            tintColor="#38D6A5"
          />
        }
        contentContainerStyle={styles.content}
        ListHeaderComponent={
          <View>
            <View style={styles.header}>
              <View>
                <Text style={styles.logo}>
                  NEXUS<Text style={styles.logoAccent}> AI</Text>
                </Text>
                <Text style={styles.subtitle}>
                  INTELLIGENT CRYPTO PLATFORM
                </Text>
              </View>

              <View style={styles.liveBadge}>
                <View style={styles.liveDot} />
                <Text style={styles.liveText}>LIVE FEED</Text>
              </View>
            </View>

            <View style={styles.hero}>
              <Text style={styles.eyebrow}>MARKET INTELLIGENCE</Text>
              <Text style={styles.heroTitle}>
                See the market.
                {"\n"}
                <Text style={styles.heroAccent}>Think ahead.</Text>
              </Text>
              <Text style={styles.heroDescription}>
                Real-time public market insights powered by CoinDCX.
              </Text>
            </View>

            <View style={styles.statsCard}>
              <Text style={styles.statLabel}>MARKETS TRACKED</Text>

              {loading && !data ? (
                <ActivityIndicator color="#38D6A5" />
              ) : (
                <Text style={styles.statValue}>
                  {data?.market_count?.toLocaleString("en-IN") ?? "—"}
                </Text>
              )}

              <Text style={styles.statFooter}>
                CoinDCX public market data
              </Text>
            </View>

            <View style={styles.sectionHeader}>
              <Text style={styles.sectionTitle}>Top Gainers</Text>
              <Text style={styles.sectionTag}>24 HOURS</Text>
            </View>

            {loading && !data ? (
              <ActivityIndicator
                size="large"
                color="#38D6A5"
                style={styles.loader}
              />
            ) : null}

            {error ? (
              <View style={styles.errorCard}>
                <Text style={styles.errorTitle}>
                  Connection unavailable
                </Text>
                <Text style={styles.errorText}>{error}</Text>
                <Text style={styles.errorHint}>
                  Check backend status and API URL.
                </Text>
              </View>
            ) : null}

            {!loading && !error && !data?.gainers?.length ? (
              <Text style={styles.emptyText}>
                No market data available.
              </Text>
            ) : null}
          </View>
        }
        renderItem={({ item }) => (
          <MarketRow item={item} positive={true} />
        )}
        ListFooterComponent={
          <View>
            <View style={styles.sectionHeader}>
              <Text style={styles.sectionTitle}>Top Losers</Text>
              <Text style={styles.sectionTag}>24 HOURS</Text>
            </View>

            {data?.losers?.map((item, index) => (
              <MarketRow
                key={`${item.market}-${index}`}
                item={item}
                positive={false}
              />
            ))}

            <View style={styles.signalSection}>
              <View style={styles.sectionHeader}>
                <Text style={styles.sectionTitle}>AI Market Signals</Text>
                <Text style={styles.sectionTag}>EXPERIMENTAL</Text>
              </View>

              <View style={styles.signalSummary}>
                <Text style={styles.signalSummaryText}>
                  Markets scanned: {signals?.market_count_scanned ?? "—"}
                </Text>
                <Text style={styles.signalSummaryText}>
                  Neutral: {signals?.neutral_count ?? "—"}
                </Text>
              </View>

              {signalError ? (
                <View style={styles.errorCard}>
                  <Text style={styles.errorTitle}>
                    Signals unavailable
                  </Text>
                  <Text style={styles.errorText}>{signalError}</Text>
                </View>
              ) : null}

              {!signals && loading ? (
                <ActivityIndicator
                  color="#38D6A5"
                  style={styles.loader}
                />
              ) : null}

              <Text style={styles.signalGroupTitle}>WATCH LONG</Text>

              {signals?.watch_long?.length ? (
                signals.watch_long.map((item, index) => (
                  <SignalRow
                    key={`${item.market}-long-${index}`}
                    item={item}
                  />
                ))
              ) : (
                <Text style={styles.emptyText}>
                  No WATCH LONG signals currently.
                </Text>
              )}

              <Text style={styles.signalGroupTitle}>WATCH SHORT</Text>

              {signals?.watch_short?.length ? (
                signals.watch_short.map((item, index) => (
                  <SignalRow
                    key={`${item.market}-short-${index}`}
                    item={item}
                  />
                ))
              ) : (
                <Text style={styles.emptyText}>
                  No WATCH SHORT signals currently.
                </Text>
              )}

              <Text style={styles.signalDisclaimer}>
                Experimental indicators based on 24-hour momentum and
                price range. These are not trade recommendations.
                No orders are placed.
              </Text>
            </View>

            <View style={styles.safetyCard}>
              <Text style={styles.safetyTitle}>
                NEXUS AI · SYSTEM STATUS
              </Text>
              <Text style={styles.safetyText}>
                Public market data only
              </Text>
              <Text style={styles.safetyText}>
                No exchange credentials stored
              </Text>
              <Text style={styles.safetyText}>
                Live trading: Disabled
              </Text>
              <View style={styles.paperBadge}>
                <Text style={styles.paperText}>
                  PAPER TRADING · UPCOMING
                </Text>
              </View>
            </View>

            <Text style={styles.footer}>
              NEXUS AI · PHASE 01 · MARKET INTELLIGENCE
            </Text>
          </View>
        }
      />
    </View>
  );
}

const styles = StyleSheet.create({
  screen: {
    flex: 1,
    backgroundColor: "#080D18",
  },
  content: {
    paddingHorizontal: 20,
    paddingTop: 55,
    paddingBottom: 40,
  },
  header: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
  },
  logo: {
    color: "#F5F7FF",
    fontSize: 25,
    fontWeight: "900",
    letterSpacing: 2,
  },
  logoAccent: {
    color: "#38D6A5",
  },
  subtitle: {
    color: "#78869F",
    fontSize: 9,
    letterSpacing: 2,
    marginTop: 5,
  },
  liveBadge: {
    flexDirection: "row",
    alignItems: "center",
    backgroundColor: "#14251F",
    padding: 10,
    borderRadius: 20,
  },
  liveDot: {
    width: 7,
    height: 7,
    borderRadius: 5,
    backgroundColor: "#38D6A5",
    marginRight: 7,
  },
  liveText: {
    color: "#38D6A5",
    fontSize: 10,
    fontWeight: "800",
  },
  hero: {
    marginTop: 45,
    marginBottom: 25,
  },
  eyebrow: {
    color: "#38D6A5",
    fontSize: 11,
    fontWeight: "800",
    letterSpacing: 2,
  },
  heroTitle: {
    color: "#F5F7FF",
    fontSize: 36,
    fontWeight: "900",
    lineHeight: 45,
    marginTop: 12,
  },
  heroAccent: {
    color: "#38D6A5",
  },
  heroDescription: {
    color: "#8792A8",
    fontSize: 13,
    lineHeight: 21,
    marginTop: 12,
  },
  statsCard: {
    backgroundColor: "#121B2C",
    borderWidth: 1,
    borderColor: "#26364D",
    borderRadius: 20,
    padding: 22,
    marginBottom: 35,
  },
  statLabel: {
    color: "#8792A8",
    fontSize: 10,
    fontWeight: "800",
    letterSpacing: 2,
  },
  statValue: {
    color: "#F5F7FF",
    fontSize: 38,
    fontWeight: "900",
    marginTop: 10,
  },
  statFooter: {
    color: "#38D6A5",
    fontSize: 11,
    marginTop: 5,
  },
  sectionHeader: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    marginBottom: 15,
    marginTop: 5,
  },
  sectionTitle: {
    color: "#F5F7FF",
    fontSize: 19,
    fontWeight: "800",
  },
  sectionTag: {
    color: "#38D6A5",
    fontSize: 10,
    fontWeight: "800",
    letterSpacing: 1,
  },
  loader: {
    marginVertical: 30,
  },
  marketRow: {
    backgroundColor: "#111A29",
    borderRadius: 15,
    padding: 16,
    marginBottom: 10,
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    borderWidth: 1,
    borderColor: "#202D40",
  },
  marketInfo: {
    flex: 1,
  },
  marketName: {
    color: "#F5F7FF",
    fontSize: 15,
    fontWeight: "800",
  },
  marketPrice: {
    color: "#B1BCD0",
    fontSize: 13,
    marginTop: 5,
  },
  volume: {
    color: "#78869F",
    fontSize: 10,
    marginTop: 5,
  },
  changeBadge: {
    paddingHorizontal: 12,
    paddingVertical: 9,
    borderRadius: 10,
  },
  changeText: {
    fontSize: 13,
    fontWeight: "900",
  },
  signalSection: {
    marginTop: 32,
  },
  signalSummary: {
    backgroundColor: "#121B2C",
    borderRadius: 12,
    padding: 14,
    marginBottom: 20,
  },
  signalSummaryText: {
    color: "#B1BCD0",
    fontSize: 12,
    marginVertical: 3,
  },
  signalGroupTitle: {
    color: "#38D6A5",
    fontSize: 12,
    fontWeight: "900",
    letterSpacing: 1.5,
    marginTop: 15,
    marginBottom: 12,
  },
  signalCard: {
    backgroundColor: "#111A29",
    borderRadius: 15,
    padding: 16,
    marginBottom: 10,
    borderWidth: 1,
    borderColor: "#26364D",
  },
  signalTop: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
  },
  signalInfo: {
    flex: 1,
  },
  signalBadge: {
    borderWidth: 1,
    borderRadius: 9,
    paddingHorizontal: 10,
    paddingVertical: 8,
  },
  signalBadgeText: {
    fontSize: 10,
    fontWeight: "900",
  },
  signalStats: {
    flexDirection: "row",
    justifyContent: "space-between",
    marginTop: 18,
    paddingTop: 14,
    borderTopWidth: 1,
    borderTopColor: "#26364D",
  },
  miniLabel: {
    color: "#78869F",
    fontSize: 9,
    fontWeight: "800",
    marginBottom: 6,
  },
  scoreValue: {
    fontSize: 13,
    fontWeight: "900",
  },
  volumeValue: {
    color: "#B1BCD0",
    fontSize: 12,
    fontWeight: "800",
  },
  signalReason: {
    color: "#78869F",
    fontSize: 10,
    marginTop: 14,
  },
  signalDisclaimer: {
    color: "#8792A8",
    fontSize: 11,
    lineHeight: 18,
    marginTop: 15,
    marginBottom: 10,
  },
  errorCard: {
    backgroundColor: "#2A1720",
    borderRadius: 15,
    padding: 17,
    marginBottom: 15,
  },
  errorTitle: {
    color: "#FF7185",
    fontWeight: "800",
    fontSize: 15,
  },
  errorText: {
    color: "#F5C5CC",
    fontSize: 12,
    marginTop: 8,
  },
  errorHint: {
    color: "#B9A0A7",
    fontSize: 11,
    marginTop: 6,
  },
  emptyText: {
    color: "#8792A8",
    fontSize: 12,
    marginVertical: 12,
  },
  safetyCard: {
    backgroundColor: "#121B2C",
    borderRadius: 18,
    borderWidth: 1,
    borderColor: "#26364D",
    padding: 18,
    marginTop: 30,
  },
  safetyTitle: {
    color: "#38D6A5",
    fontSize: 11,
    fontWeight: "900",
    letterSpacing: 1,
    marginBottom: 13,
  },
  safetyText: {
    color: "#B1BCD0",
    fontSize: 12,
    marginTop: 8,
  },
  paperBadge: {
    backgroundColor: "#24304A",
    padding: 11,
    borderRadius: 9,
    marginTop: 18,
    alignItems: "center",
  },
  paperText: {
    color: "#A9BCFF",
    fontSize: 10,
    fontWeight: "900",
    letterSpacing: 1,
  },
  footer: {
    color: "#56647B",
    fontSize: 9,
    textAlign: "center",
    marginTop: 25,
    letterSpacing: 1,
  },
});
