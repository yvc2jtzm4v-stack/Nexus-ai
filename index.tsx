import { useEffect, useState } from "react";
import { ActivityIndicator, FlatList, SafeAreaView, StyleSheet, Text, View, RefreshControl } from "react-native";

const API = process.env.EXPO_PUBLIC_API_URL ?? "http://127.0.0.1:8000";

type Market = { market: string; last_price: number; change_24h: number; volume_24h: number };
type Overview = { market_count: number; gainers: Market[]; losers: Market[] };

function money(value: number) {
  return value.toLocaleString("en-IN", { maximumFractionDigits: 6 });
}

export default function Home() {
  const [data, setData] = useState<Overview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  async function load() {
    try {
      setError("");
      const response = await fetch(`${API}/api/v1/overview?limit=8`);
      if (!response.ok) throw new Error(`API error ${response.status}`);
      setData(await response.json());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Unable to load market data");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { load(); }, []);

  const rows = data?.gainers ?? [];

  return (
    <SafeAreaView style={styles.screen}>
      <FlatList
        data={rows}
        keyExtractor={(item) => item.market}
        refreshControl={<RefreshControl refreshing={loading} onRefresh={load} tintColor="#7C9CFF" />}
        ListHeaderComponent={
          <View>
            <Text style={styles.eyebrow}>NEXUS AI · PHASE 01</Text>
            <Text style={styles.title}>Market Intelligence</Text>
            <Text style={styles.sub}>CoinDCX public market feed · Paper trading not yet enabled</Text>
            <View style={styles.card}>
              <Text style={styles.label}>MARKETS TRACKED</Text>
              {loading && !data ? <ActivityIndicator color="#8BA7FF" /> :
                <Text style={styles.big}>{data?.market_count ?? "—"}</Text>}
              <Text style={styles.note}>Live public ticker snapshot</Text>
            </View>
            <Text style={styles.section}>Top 24h movers</Text>
            {error ? <Text style={styles.error}>{error}. Check API URL and backend status.</Text> : null}
            {!loading && !error && rows.length === 0 ? <Text style={styles.note}>No market data available.</Text> : null}
          </View>
        }
        renderItem={({ item }) => (
          <View style={styles.row}>
            <View>
              <Text style={styles.symbol}>{item.market}</Text>
              <Text style={styles.price}>₹ {money(item.last_price)}</Text>
            </View>
            <Text style={[styles.change, { color: item.change_24h >= 0 ? "#42D6A4" : "#FF7885" }]}>
              {item.change_24h >= 0 ? "+" : ""}{item.change_24h.toFixed(2)}%
            </Text>
          </View>
        )}
        ListFooterComponent={
          <View style={styles.footer}>
            <Text style={styles.section}>Safety status</Text>
            <Text style={styles.note}>Public data only · No exchange API keys · No real orders</Text>
          </View>
        }
        contentContainerStyle={styles.content}
      />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: "#080D18" },
  content: { padding: 20, paddingBottom: 48 },
  eyebrow: { color: "#8BA7FF", fontSize: 11, letterSpacing: 2, fontWeight: "700", marginTop: 18 },
  title: { color: "#F5F7FF", fontSize: 30, fontWeight: "800", marginTop: 8 },
  sub: { color: "#8792A8", fontSize: 13, marginTop: 8, lineHeight: 20 },
  card: { backgroundColor: "#121B2C", borderColor: "#24324A", borderWidth: 1, borderRadius: 18, padding: 20, marginTop: 24 },
  label: { color: "#8792A8", fontSize: 10, letterSpacing: 1.5, fontWeight: "700" },
  big: { color: "#F5F7FF", fontSize: 36, fontWeight: "800", marginTop: 8 },
  note: { color: "#8792A8", fontSize: 12, marginTop: 6, lineHeight: 18 },
  section: { color: "#F5F7FF", fontSize: 18, fontWeight: "700", marginTop: 28, marginBottom: 12 },
  row: { backgroundColor: "#101827", borderRadius: 14, padding: 16, marginBottom: 9, flexDirection: "row", justifyContent: "space-between", alignItems: "center" },
  symbol: { color: "#F5F7FF", fontSize: 15, fontWeight: "700" },
  price: { color: "#AAB4C8", fontSize: 12, marginTop: 5 },
  change: { fontSize: 14, fontWeight: "800" },
  error: { color: "#FF7885", marginTop: 8, lineHeight: 20 },
  footer: { marginTop: 8, paddingBottom: 20 }
});
