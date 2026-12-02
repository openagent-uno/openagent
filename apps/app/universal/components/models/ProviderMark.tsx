import Feather from '@expo/vector-icons/Feather';
import { View } from 'react-native';
import { SvgXml } from 'react-native-svg';
import { providerMarks } from './providerMarks';
import { colors } from '../../theme';
/** Uses the app's icon library for adapters without a bundled brand mark. */
export default function ProviderMark({ vendor, access, size = 42 }: { vendor: string; access: string; size?: number }) {
  const key = access === "subscription" && vendor === "anthropic" ? "claude" : vendor === "local" ? "ollama" : vendor;
  const vector = providerMarks[key];
  return <View accessible={false} style={{ width: size, height: size, alignItems: 'center', justifyContent: 'center', borderRadius: 10, backgroundColor: '#F5F5F5' }}>
    <>{vector ? <SvgXml xml={vector} width={size * 0.64} height={size * 0.64} color="#111111" /> : <Feather name={access === 'local' ? 'server' : access === 'subscription' ? 'user' : 'cpu'} size={size * 0.55} color={colors.primary} />}</>
  </View>;
}
