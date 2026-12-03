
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

// NEXUS AI PRODUCTION BACKEND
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

export default function HomeScreen() {
  const [data, setData] = useState<Overview | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");

  const loadMarkets = useCallback(async () => {
    try {
      setError("");

      const response = await fetch(
        `${API_URL}/api/v1/overview?limit=8`
      );

      if (!response.ok) {
        throw new Error(`Server error: ${response.status}`);
      }

      const result: Overview = await response.json();

      setData(result);
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "Unable to connect to Nexus AI API"
      );
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    loadMarkets();
  }, [loadMarkets]);

  const onRefresh = () => {
    setRefreshing(true);
    loadMarkets();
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
              NEXUS AI  ·  PHASE 01  ·  MARKET INTELLIGENCE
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
    marginVertical: 20,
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
